"""Upgrade a Koji Postgres 16 data volume to Postgres 17.

The old volume is never modified or deleted. The upgrade works on a private
copy of it: the copy is started with a 16 server and dumped, the dump is
restored into a brand-new 17 volume, and the row count of every user table is
compared between the two servers. Only then is the new volume reported as
ready. Any failure removes everything this run created and leaves the old
volume exactly as it was.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OLD_IMAGE = "postgres:16-alpine"
NEW_IMAGE = "postgres:17-alpine"
UTILITY_IMAGE = "alpine"
PG_DATA = "/var/lib/postgresql/data"
# Superuser of the cluster Koji creates (see cli/compose.py).
OLD_SUPERUSER = "koji"
NEW_SUPERUSER = "postgres"

_COUNT_SQL = r"""
SELECT format('%I.%I', schemaname, tablename),
       (xpath('/row/c/text()', query_to_xml(
           format('SELECT count(*) AS c FROM %I.%I', schemaname, tablename),
           false, true, '')))[1]::text
FROM pg_tables
WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1
"""


class PgUpgradeError(Exception):
    """The upgrade failed. The old volume is untouched."""


class DockerError(Exception):
    def __init__(self, args_: list[str], returncode: int, output: str):
        self.returncode = returncode
        self.output = output
        super().__init__(f"docker {' '.join(args_)} exited {returncode}: {output}")


@dataclass(frozen=True)
class UpgradeResult:
    new_volume: str
    old_volume: str
    tables_verified: int

    def remove_old_command(self) -> str:
        return remove_old_volume_command(self.old_volume)


def remove_old_volume_command(old_volume: str) -> str:
    """The exact command a person runs to delete the old volume. Never run by us."""
    return f"docker volume rm {old_volume}"


def new_volume_name(project: str) -> str:
    return f"koji-{project}-pgdata-17"


def _docker(
    args: list[str],
    *,
    stdout_to: Path | None = None,
    stdin_from: Path | None = None,
    timeout: float | None = None,
) -> str:
    """Run `docker <args>` and return stdout. The only place docker is called."""
    stdin = stdin_from.open("rb") if stdin_from else None
    stdout = stdout_to.open("wb") if stdout_to else subprocess.PIPE
    try:
        proc = subprocess.run(
            ["docker", *args],
            stdin=stdin,
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DockerError(args, -1, str(exc)) from exc
    finally:
        if stdin:
            stdin.close()
        if stdout_to:
            stdout.close()
    err = proc.stderr.decode(errors="replace").strip()
    if proc.returncode != 0:
        out = "" if stdout_to else (proc.stdout or b"").decode(errors="replace").strip()
        raise DockerError(args, proc.returncode, "\n".join(s for s in (out, err) if s))
    return "" if stdout_to else (proc.stdout or b"").decode(errors="replace")


def _volume_exists(name: str) -> bool:
    try:
        _docker(["volume", "inspect", name])
    except DockerError:
        return False
    return True


def detect_pg_major(volume: str) -> int | None:
    """Major version in the volume's PG_VERSION, or None if missing/empty."""
    if not _volume_exists(volume):
        return None
    out = _docker(
        [
            "run",
            "--rm",
            "-v",
            f"{volume}:/d:ro",
            UTILITY_IMAGE,
            "sh",
            "-c",
            "cat /d/PG_VERSION 2>/dev/null || true",
        ]
    ).strip()
    if not out:
        return None
    try:
        return int(out.split(".")[0])
    except ValueError:
        return None


def _psql(container: str, user: str, db: str, *extra: str, **kw: Any) -> str:
    return _docker(
        ["exec", "-i", container, "psql", "-U", user, "-d", db, "-X", "-v", "ON_ERROR_STOP=1", *extra],
        **kw,
    )


def _wait_ready(container: str, user: str, attempts: int = 60, delay: float = 1.0, host: str | None = None) -> None:
    last = ""
    for _ in range(attempts):
        try:
            # On a fresh volume the entrypoint first runs a temporary server that listens on the
            # unix socket only. Passing a TCP host means only the final server satisfies this.
            args = ["-h", host] if host else []
            _psql(container, user, "postgres", *args, "-c", "SELECT 1")
            return
        except DockerError as exc:
            last = exc.output
            time.sleep(delay)
    raise DockerError(["exec", container, "psql"], 1, f"not ready: {last}")


def _count_rows(container: str, user: str) -> dict[str, int]:
    """Exact row count of every user table, keyed 'database.schema.table'."""
    dbs = _psql(
        container,
        user,
        "postgres",
        "-At",
        "-c",
        "SELECT datname FROM pg_database WHERE datallowconn AND NOT datistemplate ORDER BY 1",
    )
    counts: dict[str, int] = {}
    for db in (d for d in dbs.splitlines() if d.strip()):
        out = _psql(container, user, db, "-At", "-F", "\t", "-c", _COUNT_SQL)
        for line in out.splitlines():
            if not line.strip():
                continue
            table, _, n = line.rpartition("\t")
            counts[f"{db}.{table}"] = int(n)
    return counts


def _compare(old: dict[str, int], new: dict[str, int]) -> None:
    problems = []
    for table, n in old.items():
        if table not in new:
            problems.append(f"{table}: missing after restore (had {n} rows)")
        elif new[table] != n:
            problems.append(f"{table}: {n} rows before, {new[table]} after")
    if problems:
        raise PgUpgradeError("step 'verify row counts' failed:\n" + "\n".join(problems))


def upgrade_volume(project: str, old_volume: str, console: Any) -> UpgradeResult | None:
    """Upgrade `old_volume` (Postgres 16) into a new 17 volume.

    Returns None when there is nothing to do (no volume, empty, or already 17+).
    Raises PgUpgradeError on any failure; the old volume is never touched.
    """
    major = detect_pg_major(old_volume)
    if major is None or major >= 17:
        return None
    if major != 16:
        raise PgUpgradeError(
            f"step 'detect version' failed: {old_volume} holds Postgres {major}, only 16 can be upgraded"
        )

    new_volume = new_volume_name(project)
    if _volume_exists(new_volume):
        raise PgUpgradeError(
            f"step 'create new volume' failed: {new_volume} already exists; "
            "refusing to overwrite it. Remove or rename it and run again."
        )

    suffix = secrets.token_hex(4)
    copy_volume = f"{new_volume}-src16-{suffix}"
    old_ctr = f"koji-{project}-pgupgrade-16-{suffix}"
    new_ctr = f"koji-{project}-pgupgrade-17-{suffix}"
    created_new = False
    created_copy = False
    tmp = Path(tempfile.mkdtemp(prefix="koji-pgupgrade-"))
    step = "start"
    try:
        step = "copy old volume"
        console.print(f"Copying {old_volume} (read-only) to a scratch volume...")
        _docker(["volume", "create", copy_volume])
        created_copy = True
        _docker(
            [
                "run",
                "--rm",
                "-v",
                f"{old_volume}:/from:ro",
                "-v",
                f"{copy_volume}:/to",
                UTILITY_IMAGE,
                "sh",
                "-c",
                "cp -a /from/. /to/",
            ]
        )

        step = "start Postgres 16"
        _docker(["run", "-d", "--name", old_ctr, "-v", f"{copy_volume}:{PG_DATA}", OLD_IMAGE])
        _wait_ready(old_ctr, OLD_SUPERUSER)

        step = "pg_dumpall"
        console.print("Dumping with Postgres 16...")
        dump = tmp / "dump.sql"
        _docker(["exec", old_ctr, "pg_dumpall", "-U", OLD_SUPERUSER], stdout_to=dump)

        step = "create new volume"
        _docker(["volume", "create", new_volume])
        created_new = True

        step = "start Postgres 17"
        _docker(
            [
                "run",
                "-d",
                "--name",
                new_ctr,
                "-e",
                f"POSTGRES_USER={NEW_SUPERUSER}",
                "-e",
                f"POSTGRES_PASSWORD={secrets.token_urlsafe(24)}",
                "-v",
                f"{new_volume}:{PG_DATA}",
                NEW_IMAGE,
            ]
        )
        _wait_ready(new_ctr, NEW_SUPERUSER, host="127.0.0.1")

        step = "restore"
        console.print(f"Restoring into {new_volume} with Postgres 17...")
        _psql(new_ctr, NEW_SUPERUSER, "postgres", "-q", stdin_from=dump)

        step = "count rows"
        console.print("Comparing row counts...")
        old_counts = _count_rows(old_ctr, OLD_SUPERUSER)
        new_counts = _count_rows(new_ctr, NEW_SUPERUSER)
        step = "verify row counts"
        _compare(old_counts, new_counts)

        # Clean shutdown so the new volume is left consistent.
        step = "stop Postgres 17"
        _docker(["stop", "-t", "60", new_ctr])
    except (DockerError, PgUpgradeError, OSError) as exc:
        if created_new:
            # Only a volume this run created; the container using it goes first.
            _cleanup(["rm", "-f", new_ctr])
            _cleanup(["volume", "rm", "-f", new_volume])
        if isinstance(exc, PgUpgradeError):
            raise
        raise PgUpgradeError(f"step '{step}' failed: {exc}. The old volume {old_volume} is untouched.") from exc
    finally:
        for ctr in (new_ctr, old_ctr):
            _cleanup(["rm", "-f", ctr])
        if created_copy:
            _cleanup(["volume", "rm", "-f", copy_volume])
        shutil.rmtree(tmp, ignore_errors=True)

    return UpgradeResult(new_volume, old_volume, len(old_counts))


def _cleanup(args: list[str]) -> None:
    try:
        _docker(args)
    except DockerError:
        pass
