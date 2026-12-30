# SPDX-License-Identifier: Apache-2.0
"""`lanes-index`'s connections on real PostgreSQL 16: what `bootstrap` and
`login` leave behind (operations.md section 2.4) - an indexer that can use its
schema, a lost indexer password that can be replaced, and a revoke that is
called done only where no membership stays - and the index's own `url=`, which
connects in each form `psql -d` took.

Roles are global to a cluster, so each case that connects takes a cluster of
its own with an empty template, from `tests/pgcluster.py`. A password is
printed only to a terminal, so those runs have a pseudo-terminal."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import pty
import re
import subprocess
import sys
from pathlib import Path

import pytest

import pgcluster
from conftest import REPO

ADMIN, DATABASE = "admin", "logins_db"
BOOTSTRAP_INPUTS = ("--label", "logins-label", "--repository", "opensoft/logins-workspace",
                    "--lane", "logins-operator")


class Bench:
    """A `$HOME` of its own whose `~/.pg_service.conf` names each service."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.home.mkdir()
        self.env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", os.defpath),
                    "LANES_WORKSTATION": "logins-ws", "LC_ALL": "C.UTF-8",
                    "PYTHONDONTWRITEBYTECODE": "1"}

    def service(self, name: str, cluster, user: str) -> None:
        path = self.home / ".pg_service.conf"
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"[{name}]\nhost={cluster.root}\nport={pgcluster.PORT}\nuser={user}\n"
                         f"dbname={DATABASE}\n")
        path.chmod(0o600)

    def bootstrap(self, *args: str, pty_run: bool = False) -> subprocess.CompletedProcess:
        return self.command("bootstrap", *args, pty_run=pty_run)

    def login(self, *args: str, service: str = ADMIN, pty_run: bool = False) -> subprocess.CompletedProcess:
        return self.command("login", *args, "--admin-service", service, pty_run=pty_run)

    def command(self, *args: str, pty_run: bool) -> subprocess.CompletedProcess:
        argv = [sys.executable, str(REPO / "lanes-index"), *args]
        if not pty_run:
            return subprocess.run(argv, capture_output=True, text=True, env=self.env, timeout=120,
                                  cwd=self.home, stdin=subprocess.DEVNULL, check=False)
        primary, secondary = pty.openpty()
        try:
            with subprocess.Popen(argv, stdout=secondary, stderr=subprocess.PIPE, env=self.env,
                                  cwd=self.home, stdin=subprocess.DEVNULL) as proc:
                os.close(secondary)
                out = b""
                while True:
                    try:
                        chunk = os.read(primary, 65536)
                    except OSError:             # EIO: the child's end is closed
                        break
                    if not chunk:
                        break
                    out += chunk
                err = proc.stderr.read().decode("utf-8", "replace")
                proc.wait(timeout=120)
        finally:
            os.close(primary)
        return subprocess.CompletedProcess(argv, proc.returncode,
                                           out.decode("utf-8", "replace").replace("\r\n", "\n"), err)


def _said(proc: subprocess.CompletedProcess) -> str:
    """What a run printed, less the last field of each password-file line."""
    out = "\n".join(line.rpartition(":")[0] + ":<password>" if PGPASS_LINE.fullmatch(line) else line
                    for line in proc.stdout.splitlines())
    return f"exit {proc.returncode}\nstdout: {out}\nstderr: {proc.stderr}"


@pytest.fixture()
def empty_cluster(pg_engine):
    cluster = pgcluster.Cluster(pg_engine.bindir, "")
    try:
        cluster.start()
        yield cluster
    finally:
        cluster.destroy()


@pytest.fixture()
def engine(empty_cluster, tmp_path):
    """The case's cluster, holding none of the bootstrap's roles, and a bench
    whose service `admin` names its superuser and a database of its own."""
    empty_cluster.psql(f"CREATE DATABASE {DATABASE} TEMPLATE template0;")
    bench = Bench(tmp_path)
    bench.env["PATH"] = f"{empty_cluster.bindir}{os.pathsep}{bench.env['PATH']}"
    bench.service(ADMIN, empty_cluster, pgcluster.SUPERUSER)
    return empty_cluster, bench


PGPASS_LINE = re.compile(r"[^:\s]+:(?:\d+|\*):[^:]+:[^:]+:\S+")


def _password_of(cluster, role: str) -> str:
    return cluster.psql(f"SELECT coalesce(rolpassword, 'none') FROM pg_authid "
                        f"WHERE rolname = '{role}';").stdout.strip()


def _verifies(verifier: str, password: str) -> bool:
    """Whether a SCRAM-SHA-256 verifier is `password`'s (RFC 5803)."""
    _name, salted, keys = verifier.split("$")
    rounds, salt = salted.split(":")
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(rounds))
    client = hmac.new(key, b"Client Key", hashlib.sha256).digest()
    return base64.b64decode(keys.split(":")[0]) == hashlib.sha256(client).digest()


def test_login_rotate_gives_the_indexer_a_new_password(engine):
    """`login rotate --indexer`: the one-time password of `lanes_indexer` is
    replaced where it was lost or never made (`--no-passwords`), printed once,
    and named by the bootstrap that finds the role there already."""
    cluster, bench = engine
    early = bench.login("rotate", "--indexer", pty_run=True)
    assert early.returncode == 2 and "`bootstrap` makes it" in early.stderr, _said(early)
    first = bench.bootstrap("--admin-service", ADMIN, *BOOTSTRAP_INPUTS, "--no-passwords")
    assert first.returncode == 0, _said(first)
    assert _password_of(cluster, "lanes_indexer") == "none"
    again = bench.bootstrap("--admin-service", ADMIN, *BOOTSTRAP_INPUTS, pty_run=True)
    assert again.returncode == 0, _said(again)
    assert "login rotate --indexer` gives it a new one" in again.stdout, _said(again)
    piped = bench.login("rotate", "--indexer")
    assert piped.returncode == 2 and "stdout is not a terminal" in piped.stderr, _said(piped)
    secrets = []
    for _ in range(2):
        proc = bench.login("rotate", "--indexer", pty_run=True)
        assert proc.returncode == 0, _said(proc)
        lines = [line for line in proc.stdout.splitlines() if PGPASS_LINE.fullmatch(line)]
        assert len(lines) == 1 and ":lanes_indexer:" in lines[0], _said(proc)
        secrets.append(lines[0].rsplit(":", 1)[1])
        assert _verifies(_password_of(cluster, "lanes_indexer"), secrets[-1])
    assert secrets[0] != secrets[1]


@pytest.mark.parametrize("args, words", [
    (("add", "--indexer"), "login add takes no --indexer"),
    (("revoke", "--indexer"), "login revoke takes no --indexer"),
    (("rotate", "alice", "--indexer"), "login rotate takes --indexer alone"),
    (("rotate", "--dump-job", "--indexer"), "login rotate takes --indexer alone"),
], ids=["add", "revoke", "with-an-engineer", "with-the-dump-job"])
def test_login_takes_indexer_for_rotate_alone(tmp_path, args, words):
    proc = Bench(tmp_path).login(*args, pty_run=True)
    assert proc.returncode == 64 and words in proc.stderr, _said(proc)


def test_a_bootstrap_cut_after_its_roles_step_names_the_indexers_recovery(engine, tmp_path):
    """The roles step commits and its answer is lost: `lanes_indexer` has a
    password nobody saw, so the 69 names the command that gives a new one."""
    cluster, bench = engine
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "psql").write_text(
        f"#!/bin/sh\ncat > '{shim}/script'\n'{cluster.bindir}/psql' \"$@\" < '{shim}/script' || exit\n"
        f"if grep -q 'CREATE ROLE lanes_indexer' '{shim}/script'; then\n"
        f"  echo 'server closed the connection unexpectedly' >&2; exit 2\nfi\n")
    (shim / "psql").chmod(0o755)
    whole = bench.env["PATH"]
    bench.env["PATH"] = f"{shim}{os.pathsep}{whole}"
    cut = bench.bootstrap("--admin-service", ADMIN, *BOOTSTRAP_INPUTS, pty_run=True)
    assert cut.returncode == 69, _said(cut)
    assert "`lanes-index login rotate --indexer` gives it a new one" in cut.stderr, _said(cut)
    assert _password_of(cluster, "lanes_indexer").startswith("SCRAM-SHA-256$")
    bench.env["PATH"] = whole
    proc = bench.login("rotate", "--indexer", pty_run=True)
    assert proc.returncode == 0, _said(proc)


def test_the_bootstrap_refuses_an_index_schema_the_indexer_cannot_use(engine):
    """`CREATE SCHEMA IF NOT EXISTS ... AUTHORIZATION` passes over a schema
    another role owns, which `lanes_indexer` could then neither read nor
    write: refused (2) before any write, the owner named. The refusal's own
    steps then lead to a bootstrap that succeeds."""
    cluster, bench = engine
    cluster.psql("CREATE ROLE old_indexer LOGIN; CREATE SCHEMA lanes_index AUTHORIZATION old_indexer; "
                 "SET ROLE old_indexer; CREATE TABLE lanes_index.schema_version (version integer);",
                 dbname=DATABASE)
    full = ("--admin-service", ADMIN, *BOOTSTRAP_INPUTS, "--no-passwords")
    made = ("SELECT count(*) FROM pg_roles WHERE rolname LIKE 'lanes\\_register%' OR "
            "rolname = 'lanes_indexer' UNION ALL "
            "SELECT count(*) FROM pg_namespace WHERE nspname = 'lanes_register';")
    proc = bench.bootstrap(*full)
    assert proc.returncode == 2 and proc.stdout == "", _said(proc)
    for words in ("the schema lanes_index exists, and old_indexer owns it",
                  "ALTER SCHEMA lanes_index OWNER TO lanes_indexer", "bootstrap --roles-only makes"):
        assert words in proc.stderr, _said(proc)
    assert cluster.psql(made, dbname=DATABASE).stdout.split() == ["0", "0"], "the refused run wrote"
    roles = bench.bootstrap("--admin-service", ADMIN, "--roles-only", "--no-passwords")
    assert roles.returncode == 0, _said(roles)
    cluster.psql("ALTER SCHEMA lanes_index OWNER TO lanes_indexer;", dbname=DATABASE)
    proc = bench.bootstrap(*full)
    assert proc.returncode == 2 and "1 of its relations belong to another role" in proc.stderr, _said(proc)
    cluster.psql("ALTER TABLE lanes_index.schema_version OWNER TO lanes_indexer;", dbname=DATABASE)
    proc = bench.bootstrap(*full)
    assert proc.returncode == 0, _said(proc)
    assert cluster.psql("SELECT has_schema_privilege('lanes_indexer', 'lanes_index', 'USAGE, CREATE'), "
                        "has_table_privilege('lanes_indexer', 'lanes_index.schema_version', 'INSERT');",
                        dbname=DATABASE).stdout.strip() == "t|t"


def test_login_revoke_is_not_done_while_a_membership_stays(engine):
    """PostgreSQL 16's REVOKE ends only its own grantor's grant, and only warns
    of another's. A revoke through a second admin says which membership stays
    and whose it is, and ends 69, with the login shut; the statements it
    names finish it, and the next run is 0."""
    cluster, bench = engine
    first = bench.bootstrap("--admin-service", ADMIN, *BOOTSTRAP_INPUTS, "--no-passwords")
    assert first.returncode == 0, _said(first)
    cluster.psql("CREATE ROLE admin1 LOGIN CREATEROLE; GRANT lanes_register_writer, "
                 "lanes_register_reader TO admin1 WITH ADMIN OPTION;", dbname=DATABASE)
    bench.service("admin1", cluster, "admin1")
    held = ("SELECT count(*) FROM pg_auth_members m JOIN pg_roles a ON a.oid = m.member "
            "JOIN pg_roles g ON g.oid = m.roleid WHERE a.rolname LIKE 'lanes__\\_{}' "
            "AND g.rolname LIKE 'lanes_register%';")
    for engineer in ("alice", "bob"):
        added = bench.login("add", engineer, service="admin1", pty_run=True)
        assert added.returncode == 0, _said(added)
        assert cluster.psql(held.format(engineer), dbname=DATABASE).stdout.strip() == "2"
    own = bench.login("revoke", "bob", service="admin1")
    assert own.returncode == 0 and "NOT DONE" not in own.stdout, _said(own)
    assert cluster.psql(held.format("bob"), dbname=DATABASE).stdout.strip() == "0"

    proc = bench.login("revoke", "alice")
    assert proc.returncode == 69, _said(proc)
    assert proc.stdout.count("NOT DONE, it still holds the grant made by admin1") == 2, _said(proc)
    assert proc.stdout.count("step 3, its sessions ended") == 2, _said(proc)
    assert cluster.psql("SELECT count(*) FROM pg_roles WHERE rolname LIKE 'lanes%alice' AND rolcanlogin;",
                        dbname=DATABASE).stdout.strip() == "0"
    named = re.findall(r"REVOKE \S+ FROM \S+ GRANTED BY \S+;", proc.stderr)
    assert len(named) == 2, _said(proc)
    cluster.psql(" ".join(named), dbname=DATABASE)
    assert cluster.psql(held.format("alice"), dbname=DATABASE).stdout.strip() == "0"
    again = bench.login("revoke", "alice")
    assert again.returncode == 0, _said(again)


INDEX_URLS = {
    "a-socket-in-the-query": "postgresql:///{db}?host={root}&port={port}&user={user}",
    "an-application-name": "postgresql://{user}@/{db}?host={quoted}&port={port}&application_name=old-index",
    "a-short-connect-timeout": "postgresql://{user}@/{db}?host={quoted}&port={port}&connect_timeout=1",
    "keyword-value-pairs": "host='{root}' port={port} dbname = {db} user={user} application_name=old-index",
}


@pytest.mark.parametrize("form", INDEX_URLS)
def test_an_index_url_connects_in_each_form_psql_took(engine, tmp_path, form):
    """A file with no `register_url=` is the index's own, whose URLs went to
    `psql` as `-d <url>`: a socket in the query, `application_name=`,
    `connect_timeout=1` and `keyword=value` pairs each still connect. `status`
    names the host, the port and the database alone."""
    cluster, bench = engine
    url = INDEX_URLS[form].format(root=cluster.root, quoted=str(cluster.root).replace("/", "%2F"),
                                  port=pgcluster.PORT, db=DATABASE, user=pgcluster.SUPERUSER)
    conf = tmp_path / "lanes-index.conf"
    conf.write_text(f"url={url}\nreader_url={url}\n", encoding="utf-8")
    conf.chmod(0o600)
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "psql").write_text(f"#!/bin/sh\necho \"$PGAPPNAME $PGCONNECT_TIMEOUT\" >> '{shim}/env'\n"
                               f"exec '{cluster.bindir}/psql' \"$@\"\n")
    (shim / "psql").chmod(0o755)
    bench.env.update(LANES_INDEX_CONFIG=str(conf), PATH=f"{shim}{os.pathsep}{bench.env['PATH']}")
    proc = bench.command("status", pty_run=False)
    assert "index: wiped - " in proc.stdout, _said(proc)       # it connected, and found no index yet
    assert f"store: postgres {cluster.root}:{pgcluster.PORT}/{DATABASE} (configuration: " in proc.stdout, _said(proc)
    name = "old-index" if "application_name" in url else "lanes-index"
    timeout = "1" if "connect_timeout" in url else "5"
    assert (shim / "env").read_text().split("\n")[0] == f"{name} {timeout}"
