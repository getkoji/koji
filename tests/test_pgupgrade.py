"""Tests for cli/pgupgrade.py. Docker is mocked except in the slow test."""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid

import pytest

from cli import pgupgrade
from cli.pgupgrade import DockerError, PgUpgradeError, detect_pg_major, upgrade_volume


class FakeConsole:
    def print(self, *a, **k):
        pass


class FakeDocker:
    """Dispatches on the docker subcommand and records every call."""

    def __init__(self, version="16", volumes=("old",), fail=None, new_counts=None):
        self.version = version
        self.volumes = set(volumes)
        self.fail = fail  # substring of a joined arg list that should fail
        self.calls: list[list[str]] = []
        self.old_counts = [("public.t", 5), ("public.u", 0)]
        self.new_counts = new_counts

    def __call__(self, args, *, stdout_to=None, stdin_from=None, timeout=None):
        self.calls.append(list(args))
        joined = " ".join(args)
        if self.fail and self.fail in joined:
            raise DockerError(args, 1, "boom")
        if args[:2] == ["volume", "inspect"]:
            if args[2] not in self.volumes:
                raise DockerError(args, 1, "no such volume")
            return "[]"
        if args[:2] == ["volume", "create"]:
            self.volumes.add(args[2])
            return args[2]
        if args[:2] == ["volume", "rm"]:
            self.volumes.discard(args[-1])
            return ""
        if args[0] == "run" and "cat /d/PG_VERSION" in joined:
            return self.version
        if args[0] == "exec" and "pg_dumpall" in args:
            stdout_to.write_text("-- dump")
            return ""
        if args[0] == "exec" and "psql" in args:
            ctr = args[2]
            if "pg_database" in joined:
                return "koji\n"
            if "pg_tables" in joined:
                counts = self.old_counts
                if "-17-" in ctr and self.new_counts is not None:
                    counts = self.new_counts
                return "".join(f"{t}\t{n}\n" for t, n in counts)
            return ""
        return ""

    def index(self, needle):
        return next(i for i, c in enumerate(self.calls) if needle in " ".join(c))


@pytest.fixture
def fake(monkeypatch):
    def install(**kw):
        f = FakeDocker(**kw)
        monkeypatch.setattr(pgupgrade, "_docker", f)
        monkeypatch.setattr(pgupgrade.time, "sleep", lambda s: None)
        return f

    return install


def _no_old_rm(f: FakeDocker):
    for c in f.calls:
        assert not (c[:2] == ["volume", "rm"] and "old" in c[2:])


def _temp_containers_removed(f: FakeDocker):
    assert sum(1 for c in f.calls if c[:2] == ["rm", "-f"]) >= 2


def test_missing_volume(fake):
    f = fake(volumes=())
    assert detect_pg_major("old") is None
    assert upgrade_volume("p", "old", FakeConsole()) is None
    assert not any(c[0] == "run" for c in f.calls)


def test_empty_volume(fake):
    fake(version="")
    assert detect_pg_major("old") is None


def test_already_17(fake):
    f = fake(version="17")
    assert upgrade_volume("p", "old", FakeConsole()) is None
    assert not any("pg_dumpall" in c for c in f.calls)


def test_upgrade_runs_steps_in_order(fake):
    f = fake()
    res = upgrade_volume("p", "old", FakeConsole())
    assert res.new_volume == "koji-p-pgdata-17"
    assert res.old_volume == "old"
    assert res.remove_old_command() == "docker volume rm old"
    restore = f.index("ON_ERROR_STOP=1 -q")
    assert f.index("pg_dumpall") < restore < f.index("pg_tables")
    assert "koji-p-pgdata-17" in f.volumes
    assert "old" in f.volumes
    _no_old_rm(f)
    # the old volume is only ever mounted read-only
    for c in f.calls:
        for a in c:
            if a.startswith("old:"):
                assert a.endswith(":ro")
    _temp_containers_removed(f)


def test_new_server_readiness_uses_tcp(fake):
    f = fake()
    upgrade_volume("p", "old", FakeConsole())
    probes = [c for c in f.calls if c[0] == "exec" and "SELECT 1" in c]
    new_probes = [c for c in probes if "-17-" in c[2]]
    assert new_probes
    for c in new_probes:
        assert c[c.index("-h") + 1] == "127.0.0.1"


def test_row_count_mismatch(fake):
    f = fake(new_counts=[("public.t", 4), ("public.u", 0)])
    with pytest.raises(PgUpgradeError, match="public.t"):
        upgrade_volume("p", "old", FakeConsole())
    assert "koji-p-pgdata-17" not in f.volumes
    assert "old" in f.volumes
    _no_old_rm(f)
    _temp_containers_removed(f)


def test_missing_table(fake):
    f = fake(new_counts=[("public.t", 5)])
    with pytest.raises(PgUpgradeError, match="missing"):
        upgrade_volume("p", "old", FakeConsole())
    assert "koji-p-pgdata-17" not in f.volumes


def test_dump_failure(fake):
    f = fake(fail="pg_dumpall")
    with pytest.raises(PgUpgradeError, match="pg_dumpall"):
        upgrade_volume("p", "old", FakeConsole())
    assert "koji-p-pgdata-17" not in f.volumes
    assert "old" in f.volumes
    _no_old_rm(f)
    _temp_containers_removed(f)


def test_restore_failure_removes_new_volume(fake):
    f = fake(fail="ON_ERROR_STOP=1 -q")
    with pytest.raises(PgUpgradeError, match="restore"):
        upgrade_volume("p", "old", FakeConsole())
    assert "koji-p-pgdata-17" not in f.volumes
    _no_old_rm(f)


def test_existing_new_volume_is_never_touched(fake):
    f = fake(volumes=("old", "koji-p-pgdata-17"))
    with pytest.raises(PgUpgradeError, match="already exists"):
        upgrade_volume("p", "old", FakeConsole())
    assert "koji-p-pgdata-17" in f.volumes
    assert not any(c[:2] == ["volume", "rm"] for c in f.calls)


@pytest.mark.slow
def test_real_upgrade():
    if not shutil.which("docker"):
        pytest.skip("docker not available")
    pid = uuid.uuid4().hex[:8]
    project = f"pgtest-{pid}"
    old = f"koji-{project}-pgdata"
    new = pgupgrade.new_volume_name(project)
    ctr = f"koji-pgtest-{pid}"
    env = ["-e", "POSTGRES_USER=koji", "-e", "POSTGRES_PASSWORD=koji", "-e", "POSTGRES_DB=koji"]

    def sh(*a):
        return subprocess.run(["docker", *a], capture_output=True, text=True, check=True).stdout

    def psql(sql):
        return sh("exec", ctr, "psql", "-U", "koji", "-d", "koji", "-At", "-c", sql)

    def ready():
        for _ in range(60):
            r = subprocess.run(
                ["docker", "exec", ctr, "psql", "-U", "koji", "-d", "koji", "-c", "select 1"],
                capture_output=True,
            )
            if r.returncode == 0:
                return
            time.sleep(1)
        raise AssertionError("postgres not ready")

    try:
        sh("volume", "create", old)
        sh("run", "-d", "--name", ctr, *env, "-v", f"{old}:/var/lib/postgresql/data", "postgres:16-alpine")
        ready()
        psql("create table t(id int primary key, v text)")
        psql("insert into t select g, 'row'||g from generate_series(1,1000) g")
        sh("stop", ctr)
        sh("rm", ctr)

        res = upgrade_volume(project, old, FakeConsole())
        assert res.new_volume == new

        sh("run", "-d", "--name", ctr, *env, "-v", f"{new}:/var/lib/postgresql/data", "postgres:17-alpine")
        ready()
        assert psql("select count(*), sum(id) from t").strip() == "1000|500500"
        sh("rm", "-f", ctr)
        assert detect_pg_major(old) == 16
    finally:
        subprocess.run(["docker", "rm", "-f", ctr], capture_output=True)
        for v in (old, new):
            subprocess.run(["docker", "volume", "rm", "-f", v], capture_output=True)
