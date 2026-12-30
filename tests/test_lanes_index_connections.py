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
