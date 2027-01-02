# SPDX-License-Identifier: Apache-2.0
"""`lanes-index`'s connections on real PostgreSQL 16: what `bootstrap` and
`login` leave behind (operations.md section 2.4) - an indexer that can use its
schema, and a revoke that is called done only where no membership stays - and
what `status` says of where the index's own `url=` connects.

Roles are global to a cluster, so each case that connects takes a cluster of
its own with an empty template, from `tests/pgcluster.py`. A password is
printed only to a terminal, so those runs have a pseudo-terminal."""
from __future__ import annotations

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


@pytest.fixture
def empty_cluster(pg_engine):
    cluster = pgcluster.Cluster(pg_engine.bindir, "")
    try:
        cluster.start()
        yield cluster
    finally:
        cluster.destroy()


@pytest.fixture
def engine(empty_cluster, tmp_path):
    """The case's cluster, holding none of the bootstrap's roles, and a bench
    whose service `admin` names its superuser and a database of its own."""
    empty_cluster.psql(f"CREATE DATABASE {DATABASE} TEMPLATE template0;")
    bench = Bench(tmp_path)
    bench.env["PATH"] = f"{empty_cluster.bindir}{os.pathsep}{bench.env['PATH']}"
    bench.service(ADMIN, empty_cluster, pgcluster.SUPERUSER)
    return empty_cluster, bench


PGPASS_LINE = re.compile(r"[^:\s]+:(?:\d+|\*):[^:]+:[^:]+:\S+")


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
    assert proc.returncode == 2, _said(proc)
    assert proc.stdout == "", _said(proc)
    for words in ("the schema lanes_index exists, and old_indexer owns it",
                  "ALTER SCHEMA lanes_index OWNER TO lanes_indexer", "bootstrap --roles-only makes"):
        assert words in proc.stderr, _said(proc)
    assert cluster.psql(made, dbname=DATABASE).stdout.split() == ["0", "0"], "the refused run wrote"
    roles = bench.bootstrap("--admin-service", ADMIN, "--roles-only", "--no-passwords")
    assert roles.returncode == 0, _said(roles)
    cluster.psql("ALTER SCHEMA lanes_index OWNER TO lanes_indexer;", dbname=DATABASE)
    proc = bench.bootstrap(*full)
    assert proc.returncode == 2, _said(proc)
    assert "1 relation in it belongs to another role" in proc.stderr, _said(proc)
    cluster.psql("ALTER TABLE lanes_index.schema_version OWNER TO lanes_indexer;", dbname=DATABASE)
    proc = bench.bootstrap(*full)
    assert proc.returncode == 0, _said(proc)
    assert cluster.psql("SELECT has_schema_privilege('lanes_indexer', 'lanes_index', 'USAGE, CREATE'), "
                        "has_table_privilege('lanes_indexer', 'lanes_index.schema_version', 'INSERT');",
                        dbname=DATABASE).stdout.strip() == "t|t"


def test_the_bootstrap_at_primary_passes_over_the_index_schemas_owner(engine):
    """With the switch at `primary` the bootstrap verifies and changes nothing
    (operations.md section 2.4), so who owns `lanes_index` is not refused. The
    same owner, with the switch back at `files`, is."""
    cluster, bench = engine
    full = ("--admin-service", ADMIN, *BOOTSTRAP_INPUTS, "--no-passwords")
    first = bench.bootstrap(*full)
    assert first.returncode == 0, _said(first)
    cluster.psql("CREATE ROLE old_indexer; ALTER SCHEMA lanes_index OWNER TO old_indexer; "
                 "UPDATE lanes_register.register_switch SET mode = 'primary', "
                 "marker_state = 'present', import_commit = repeat('a', 40), "
                 "import_tree = repeat('b', 40), import_seq = 0, marker_seq = 1, "
                 "marker_commit = repeat('c', 40) WHERE id = 1;", dbname=DATABASE)
    proc = bench.bootstrap(*full)
    assert proc.returncode == 0, _said(proc)
    cluster.psql("UPDATE lanes_register.register_switch SET mode = 'files', "
                 "marker_state = 'absent' WHERE id = 1;", dbname=DATABASE)
    proc = bench.bootstrap(*full)
    assert proc.returncode == 2, _said(proc)
    assert "old_indexer owns it" in proc.stderr, _said(proc)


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
    assert own.returncode == 0, _said(own)
    assert "NOT DONE" not in own.stdout, _said(own)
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


def test_status_names_the_host_port_and_database_alone(engine, tmp_path):
    """`status` prints where the index's `url=` connects from the parts it is
    mapped to, never from its text: no user, and so nothing a mistyped
    password could be read as."""
    cluster, bench = engine
    host = str(cluster.root).replace("/", "%2F")
    url = f"postgresql://{pgcluster.SUPERUSER}@{host}:{pgcluster.PORT}/{DATABASE}"
    conf = tmp_path / "lanes-index.conf"
    conf.write_text(f"url={url}\nreader_url={url}\n", encoding="utf-8")
    conf.chmod(0o600)
    bench.env["LANES_INDEX_CONFIG"] = str(conf)
    proc = bench.command("status", pty_run=False)
    assert "index: wiped - " in proc.stdout, _said(proc)       # it connected, and found no index yet
    where = f"store: postgres {cluster.root}:{pgcluster.PORT}/{DATABASE} (configuration: "
    assert where in proc.stdout, _said(proc)


def test_status_brackets_an_ipv6_host(tmp_path):
    """An IPv6 address is bracketed, so that its port can be told from it."""
    bench = Bench(tmp_path)
    conf = tmp_path / "lanes-index.conf"
    conf.write_text("url=postgresql://u@[::1]:1/d\nreader_url=postgresql://u@[::1]:1/d\n",
                    encoding="utf-8")
    conf.chmod(0o600)
    bench.env["LANES_INDEX_CONFIG"] = str(conf)
    proc = bench.command("status", pty_run=False)
    assert "store: postgres [::1]:1/d (configuration: " in proc.stdout, _said(proc)
