"""koji start upgrades a Postgres 16 volume before starting; docker is mocked."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest
import yaml

from cli import cluster, pgupgrade
from cli.config import KojiConfig

OLD = "koji-p-pgdata"
NEW = "koji-p-pgdata-17"


@pytest.fixture
def env(tmp_path, monkeypatch):
    calls: list[str] = []
    cfg = KojiConfig(project="p")
    monkeypatch.setattr(cluster, "check_port_conflicts", lambda c: None)
    monkeypatch.setattr(cluster, "_is_cluster_running", lambda c: False)
    monkeypatch.setattr(cluster, "wait_for_health", lambda *a, **k: True)
    monkeypatch.setattr(cluster.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stderr=""))

    def run_compose(args, koji_dir):
        calls.append("compose " + " ".join(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(cluster, "run_compose", run_compose)
    out: list[str] = []
    monkeypatch.setattr(cluster.console, "print", lambda *a, **k: out.append(" ".join(str(x) for x in a)))
    return SimpleNamespace(cfg=cfg, calls=calls, out=out, path=tmp_path / "koji.yaml", dir=tmp_path)


def _db_volumes(env):
    compose = yaml.safe_load((env.dir / ".koji" / "docker-compose.yaml").read_text())
    return compose["services"]["koji-db"]["volumes"][0], compose["volumes"]


def test_16_volume_upgrades_before_up_and_compose_uses_new_volume(env, monkeypatch):
    monkeypatch.setattr(pgupgrade, "detect_pg_major", lambda v: 16)

    def upgrade(project, old, console):
        env.calls.append("upgrade")
        return pgupgrade.UpgradeResult(new_volume=NEW, old_volume=old, tables_verified=3)

    monkeypatch.setattr(pgupgrade, "upgrade_volume", upgrade)
    cluster.start_cluster(env.cfg, config_path=env.path)
    assert env.calls.index("upgrade") < env.calls.index("compose up -d")
    mount, volumes = _db_volumes(env)
    assert mount.startswith(f"{NEW}:")
    assert NEW in volumes and OLD not in volumes
    # Persisted: a later start uses the recorded volume without upgrading again.
    env.calls.clear()
    cluster.start_cluster(env.cfg, config_path=env.path)
    assert "upgrade" not in env.calls
    assert _db_volumes(env)[0].startswith(f"{NEW}:")


def test_success_output_names_old_volume_and_rm_command(env, monkeypatch):
    monkeypatch.setattr(pgupgrade, "detect_pg_major", lambda v: 16)
    monkeypatch.setattr(pgupgrade, "upgrade_volume", lambda p, o, c: pgupgrade.UpgradeResult(NEW, o, 1))
    cluster.start_cluster(env.cfg, config_path=env.path)
    text = "\n".join(env.out)
    assert OLD in text
    assert f"docker volume rm {OLD}" in text


def test_failure_keeps_old_volume_and_exits_nonzero(env, monkeypatch):
    monkeypatch.setattr(pgupgrade, "detect_pg_major", lambda v: 16)

    def boom(project, old, console):
        raise pgupgrade.PgUpgradeError("step 'restore' failed: boom")

    monkeypatch.setattr(pgupgrade, "upgrade_volume", boom)
    with pytest.raises(SystemExit) as e:
        cluster.start_cluster(env.cfg, config_path=env.path)
    assert e.value.code != 0
    text = "\n".join(env.out)
    assert "step 'restore' failed" in text
    assert OLD in text and "untouched" in text
    assert env.calls == []  # nothing started
    assert not (env.dir / ".koji" / "pgdata.json").exists()
    assert not (env.dir / ".koji" / "docker-compose.yaml").exists()


@pytest.mark.parametrize("major", [None, 17])
def test_no_16_volume_no_upgrade(env, monkeypatch, major):
    monkeypatch.setattr(pgupgrade, "detect_pg_major", lambda v: major)
    monkeypatch.setattr(pgupgrade, "upgrade_volume", lambda *a: pytest.fail("upgrade called"))
    cluster.start_cluster(env.cfg, config_path=env.path)
    assert _db_volumes(env)[0].startswith(f"{OLD}:")


def _upgraded(env, monkeypatch):
    """Run an upgrade; return the list of upgrade_volume calls and docker commands."""
    upgrades: list[str] = []
    docker: list[list[str]] = []
    monkeypatch.setattr(pgupgrade, "detect_pg_major", lambda v: 16)

    def upgrade(project, old, console):
        upgrades.append(old)
        return pgupgrade.UpgradeResult(new_volume=NEW, old_volume=old, tables_verified=1)

    monkeypatch.setattr(pgupgrade, "upgrade_volume", upgrade)

    def run(cmd, *a, **k):
        docker.append(list(cmd))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(cluster.subprocess, "run", run)
    cluster.start_cluster(env.cfg, config_path=env.path)
    assert upgrades == [OLD]
    return upgrades, docker


def _assert_not_resurrected(env, upgrades, docker):
    env.calls.clear()
    cluster.start_cluster(env.cfg, config_path=env.path)
    assert upgrades == [OLD]  # upgrade_volume not called a second time
    assert ["docker", "volume", "rm", OLD] not in docker  # old volume kept
    assert _db_volumes(env)[0].startswith(f"{NEW}:")


def test_clean_then_start_does_not_upgrade_again(env, monkeypatch):
    upgrades, docker = _upgraded(env, monkeypatch)
    cluster.start_cluster(env.cfg, clean=True, config_path=env.path)
    assert ["docker", "volume", "rm", NEW] in docker
    _assert_not_resurrected(env, upgrades, docker)


def test_destroy_then_start_does_not_upgrade_again(env, monkeypatch):
    upgrades, docker = _upgraded(env, monkeypatch)
    cluster.destroy_cluster(config_path=env.path)
    assert ["docker", "volume", "rm", NEW] in docker
    _assert_not_resurrected(env, upgrades, docker)


def test_clean_with_only_pgdata_record_removes_new_volume(env, monkeypatch):
    upgrades, docker = _upgraded(env, monkeypatch)
    (env.dir / ".koji" / "docker-compose.yaml").unlink()
    docker.clear()
    cluster.start_cluster(env.cfg, clean=True, config_path=env.path)
    assert ["docker", "volume", "rm", NEW] in docker
    assert upgrades == [OLD]
    assert ["docker", "volume", "rm", OLD] not in docker
