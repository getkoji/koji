"""Cluster lifecycle management."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import httpx
from rich.console import Console

from cli.config import KojiConfig, load_config

from . import pgupgrade
from .compose import default_pgdata_volume, record_pgdata_volume, recorded_pgdata_volume, write_compose
from .doctor import _port_available

console = Console()

KOJI_DIR = ".koji"


def get_project_dir(config_path: Path | None = None) -> str:
    if config_path is not None:
        return str(config_path.resolve().parent)
    return str(Path.cwd())


def get_koji_dir(project_dir: str | None = None) -> Path:
    root = Path(project_dir) if project_dir else Path.cwd()
    koji_dir = root / KOJI_DIR
    koji_dir.mkdir(exist_ok=True)
    return koji_dir


def load_project_config(config_path: Path | None = None) -> KojiConfig:
    """Load koji.yaml from config_path, or from the current directory if not given."""
    if config_path is None:
        config_path = Path.cwd() / "koji.yaml"
    else:
        config_path = config_path.resolve()
    if not config_path.exists():
        console.print(f"[red]No koji.yaml found at: {config_path}[/red]")
        if config_path == (Path.cwd() / "koji.yaml").resolve():
            console.print("Run [bold]koji init[/bold] to create one, or cd to a directory with a koji.yaml.")
        raise SystemExit(1)
    return load_config(config_path)


def save_cluster_state(config: KojiConfig, koji_dir: Path | None = None) -> None:
    """Save cluster metadata for status/stop commands."""
    if koji_dir is None:
        koji_dir = get_koji_dir()
    state = {
        "project": config.project,
        "cluster_name": config.cluster.name,
        "base_port": config.cluster.base_port,
        "ui_port": config.cluster.ui_port,
        "server_port": config.cluster.server_port,
        "parse_port": config.cluster.parse_port,
        "ollama_port": config.cluster.ollama_port,
        "started_at": time.time(),
    }
    with open(koji_dir / "cluster.json", "w") as f:
        json.dump(state, f, indent=2)


def load_cluster_state(project_dir: str | None = None) -> dict | None:
    """Load saved cluster state."""
    root = Path(project_dir) if project_dir else Path.cwd()
    state_path = root / KOJI_DIR / "cluster.json"
    if not state_path.exists():
        return None
    with open(state_path) as f:
        return json.load(f)


def run_compose(args: list[str], koji_dir: Path) -> subprocess.CompletedProcess:
    """Run a docker compose command."""
    compose_file = str(koji_dir / "docker-compose.yaml")
    cmd = ["docker", "compose", "-f", compose_file, *args]
    return subprocess.run(cmd, capture_output=True, text=True)


def _get_port_map(config: KojiConfig) -> dict[str, int]:
    """Return a mapping of service name to port for all cluster services."""
    cluster = config.cluster
    return {
        "UI": cluster.ui_port,
        "Server": cluster.server_port,
        "Ollama": cluster.ollama_port,
        "Parse": cluster.parse_port,
    }


def find_available_base_port(current_base: int) -> int | None:
    """Scan upward from current base_port in increments of 100 to find a free range.

    Returns the first base_port where all 5 derived ports are available,
    or None if nothing found within a reasonable range.
    """
    from cli.config import ClusterConfig

    # Start at the next multiple of 100 above current
    candidate = ((current_base // 100) + 1) * 100
    for _ in range(50):  # don't scan forever
        test_config = KojiConfig(cluster=ClusterConfig(base_port=candidate))
        ports = _get_port_map(test_config)
        if all(_port_available(p) for p in ports.values()):
            return candidate
        candidate += 100
    return None


def check_port_conflicts(config: KojiConfig) -> None:
    """Check all required ports and exit with a helpful message if any are in use."""
    ports = _get_port_map(config)
    results = {name: _port_available(port) for name, port in ports.items()}

    if all(results.values()):
        return  # all clear

    console.print("\n[bold red]Port conflict detected:[/bold red]")
    for name, port in ports.items():
        available = results[name]
        if available:
            console.print(f"  [green]✓[/green] {port} ({name}) — available")
        else:
            console.print(f"  [red]✗[/red] {port} ({name}) — already in use")

    suggestion = find_available_base_port(config.cluster.base_port)
    if suggestion is not None:
        console.print(f"\nSuggestion: set [bold]base_port: {suggestion}[/bold] in koji.yaml")
    else:
        console.print("\nCould not find a free port range. Free up ports and try again.")

    console.print()
    raise SystemExit(1)


def _is_cluster_running(config: KojiConfig) -> bool:
    """Check if the cluster is already running by probing the server health endpoint."""
    server_url = f"http://127.0.0.1:{config.cluster.server_port}"
    return check_health(server_url)


def _remove_upgraded_volume(project_dir: str) -> None:
    """Remove the volume a Postgres upgrade created, but keep the record of it.

    The old Postgres 16 volume is kept and no longer declared in compose, so
    `compose down -v` leaves it. The record must stay: without it the next
    start sees the 16 volume again and upgrades it, bringing the data back.
    With it, the next start uses a fresh, empty 17 volume under the same name.
    """
    volume = recorded_pgdata_volume(project_dir)
    if volume is None:
        return
    subprocess.run(["docker", "volume", "rm", volume], capture_output=True, check=False)


def _upgrade_pgdata_if_needed(config: KojiConfig, project_dir: str) -> None:
    """Upgrade a Postgres 16 pgdata volume to 17 before the cluster starts."""
    if recorded_pgdata_volume(project_dir) is not None:
        return  # already upgraded
    old_volume = default_pgdata_volume(config.project)
    try:
        major = pgupgrade.detect_pg_major(old_volume)
        if major != 16:
            return
        console.print(
            f"  [yellow]Volume {old_volume} holds Postgres 16 data; upgrading it to Postgres 17.[/yellow]\n"
            "  This may take a while on large databases. Your data stays on the old volume until it is done."
        )
        result = pgupgrade.upgrade_volume(config.project, old_volume, console)
    except (pgupgrade.PgUpgradeError, pgupgrade.DockerError) as exc:
        console.print(f"[red]Postgres upgrade failed:[/red] {exc}")
        console.print(f"  The cluster remains on the old volume {old_volume}, untouched. Nothing was started.")
        raise SystemExit(1) from exc
    if result is None:
        return
    record_pgdata_volume(project_dir, result.new_volume)
    console.print(f"  [green]Upgraded to Postgres 17; data is now in volume {result.new_volume}.[/green]")
    console.print(f"  The old volume {result.old_volume} was kept. Once you are satisfied, remove it with:")
    console.print(f"    {result.remove_old_command()}\n")


def start_cluster(config: KojiConfig, dev: bool = False, clean: bool = False, config_path: Path | None = None) -> None:
    """Start the Koji cluster.

    By default, pre-built images are pulled from ghcr.io/getkoji. Pass
    ``dev=True`` (or set ``cluster.dev: true`` in koji.yaml) to build images
    from local source — the contributor workflow.

    Pass ``clean=True`` to destroy existing data before starting fresh.
    """
    project_dir = get_project_dir(config_path)
    koji_dir = get_koji_dir(project_dir)

    # CLI flag wins; otherwise fall back to the cluster config flag.
    dev_mode = dev or config.cluster.dev

    # Clean start: destroy existing cluster data first
    if clean:
        if not (koji_dir / "docker-compose.yaml").exists():
            # The volume may be known only from pgdata.json.
            _remove_upgraded_volume(project_dir)
        else:
            console.print(f"\n[bold yellow]Resetting cluster [cyan]{config.project}[/cyan]...[/bold yellow]")
            result = run_compose(["down", "-v", "--remove-orphans"], koji_dir)
            if result.returncode != 0:
                console.print(f"[red]Reset failed:[/red]\n{result.stderr}")
                raise SystemExit(1)
            (koji_dir / "cluster.json").unlink(missing_ok=True)
            _remove_upgraded_volume(project_dir)
            console.print("  Removed containers, volumes, and state.\n")

    # If cluster is already running, show status instead of re-starting
    state = load_cluster_state(project_dir)
    if state is not None and _is_cluster_running(config):
        console.print(f"\n[bold green]Koji cluster [cyan]{config.project}[/cyan] is already running:[/bold green]\n")
        console.print(f"  [bold]Dashboard:[/bold]   http://127.0.0.1:{config.cluster.ui_port}")
        console.print(f"  [bold]API Server:[/bold]  http://127.0.0.1:{config.cluster.server_port}")
        console.print(f"  [bold]Parse:[/bold]       http://127.0.0.1:{config.cluster.parse_port}")
        console.print(f"  [bold]Ollama:[/bold]      http://127.0.0.1:{config.cluster.ollama_port}")
        console.print()
        console.print("[dim]To restart, run [bold]koji stop[/bold] then [bold]koji start[/bold].[/dim]")
        console.print("[dim]To wipe all data, run [bold]koji start --clean[/bold].[/dim]")
        console.print()
        return

    # Check for port conflicts before doing anything with Docker
    check_port_conflicts(config)

    console.print(f"\n[bold]Starting Koji cluster [cyan]{config.project}[/cyan]...[/bold]\n")

    _upgrade_pgdata_if_needed(config, project_dir)

    # Generate docker-compose
    compose_path = write_compose(config, project_dir, str(koji_dir), dev=dev_mode)
    console.print(f"  Generated {compose_path}")

    if dev_mode:
        console.print("  Building containers from source (dev mode)...")
        result = run_compose(["build", "--quiet"], koji_dir)
        if result.returncode != 0:
            console.print(f"[red]Build failed:[/red]\n{result.stderr}")
            raise SystemExit(1)
    else:
        console.print(f"  Pulling images (ghcr.io/getkoji, tag: {config.cluster.version})...")
        # Stream pull output so users see progress on large downloads.
        compose_file = str(koji_dir / "docker-compose.yaml")
        pull_result = subprocess.run(
            ["docker", "compose", "-f", compose_file, "pull"],
        )
        if pull_result.returncode != 0:
            console.print("[red]Pull failed.[/red] Run [bold]koji start --dev[/bold] to build from source instead.")
            raise SystemExit(1)

    console.print("  Starting services...")
    result = run_compose(["up", "-d"], koji_dir)
    if result.returncode != 0:
        console.print(f"[red]Start failed:[/red]\n{result.stderr}")
        raise SystemExit(1)

    # Save state
    save_cluster_state(config, koji_dir)

    # Wait for server health
    server_url = f"http://127.0.0.1:{config.cluster.server_port}"
    healthy = wait_for_health(server_url, timeout=30)

    if not healthy:
        console.print("[yellow]  Server is still starting up...[/yellow]")

    # Print status
    console.print(f"\n[bold green]Koji cluster [cyan]{config.project}[/cyan] is running:[/bold green]\n")
    console.print(f"  [bold]Dashboard:[/bold]   http://127.0.0.1:{config.cluster.ui_port}")
    console.print(f"  [bold]API Server:[/bold]  http://127.0.0.1:{config.cluster.server_port}")
    console.print(f"  [bold]Parse:[/bold]       http://127.0.0.1:{config.cluster.parse_port}")
    console.print(f"  [bold]Ollama:[/bold]      http://127.0.0.1:{config.cluster.ollama_port}")
    console.print()


def stop_cluster(config_path: Path | None = None) -> None:
    """Stop the Koji cluster."""
    project_dir = get_project_dir(config_path)
    koji_dir = Path(project_dir) / KOJI_DIR
    state = load_cluster_state(project_dir)

    if not (koji_dir / "docker-compose.yaml").exists():
        console.print("[yellow]No running cluster found in this directory.[/yellow]")
        raise SystemExit(1)

    project_name = state["project"] if state else "unknown"
    console.print(f"\n[bold]Stopping Koji cluster [cyan]{project_name}[/cyan]...[/bold]")

    result = run_compose(["down"], koji_dir)
    if result.returncode != 0:
        console.print(f"[red]Stop failed:[/red]\n{result.stderr}")
        raise SystemExit(1)

    console.print("[bold green]Cluster stopped.[/bold green]\n")


def destroy_cluster(config_path: Path | None = None) -> None:
    """Stop the cluster and remove all containers, volumes, and data."""
    project_dir = get_project_dir(config_path)
    koji_dir = Path(project_dir) / KOJI_DIR
    state = load_cluster_state(project_dir)

    if not (koji_dir / "docker-compose.yaml").exists():
        console.print("[yellow]No cluster found in this directory.[/yellow]")
        raise SystemExit(1)

    project_name = state["project"] if state else "unknown"
    console.print(f"\n[bold red]Destroying Koji cluster [cyan]{project_name}[/cyan]...[/bold red]")
    console.print("  This will delete all data (database, uploads, cache).\n")

    result = run_compose(["down", "-v", "--remove-orphans"], koji_dir)
    if result.returncode != 0:
        console.print(f"[red]Destroy failed:[/red]\n{result.stderr}")
        raise SystemExit(1)

    _remove_upgraded_volume(project_dir)

    # Remove the generated compose file and state
    (koji_dir / "docker-compose.yaml").unlink(missing_ok=True)
    (koji_dir / "state.json").unlink(missing_ok=True)

    console.print("[bold green]Cluster destroyed. All data removed.[/bold green]\n")


def cluster_status(config_path: Path | None = None) -> None:
    """Show cluster status."""
    state = load_cluster_state(get_project_dir(config_path) if config_path else None)
    if state is None:
        console.print("[yellow]No cluster state found. Is a cluster running in this directory?[/yellow]")
        raise SystemExit(1)

    console.print(f"\n[bold]Koji cluster [cyan]{state['project']}[/cyan][/bold]\n")

    services = [
        ("Dashboard", state["ui_port"], f"http://127.0.0.1:{state['ui_port']}"),
        ("API Server", state["server_port"], f"http://127.0.0.1:{state['server_port']}"),
        ("Parse", state.get("parse_port", "?"), f"http://127.0.0.1:{state.get('parse_port', '?')}"),
        ("Ollama", state["ollama_port"], f"http://127.0.0.1:{state['ollama_port']}"),
    ]

    for name, port, url in services:
        healthy = check_health(url)
        status_icon = "[green]●[/green]" if healthy else "[red]●[/red]"
        status_text = "healthy" if healthy else "unreachable"
        console.print(f"  {status_icon} [bold]{name:<12}[/bold] :{port}  {status_text}")

    # Uptime
    if "started_at" in state:
        uptime = int(time.time() - state["started_at"])
        minutes, seconds = divmod(uptime, 60)
        hours, minutes = divmod(minutes, 60)
        console.print(f"\n  Uptime: {hours}h {minutes}m {seconds}s")

    console.print()


def check_health(base_url: str, path: str = "/health") -> bool:
    """Check if a service is healthy."""
    try:
        # For ollama, the health endpoint is just /
        if "ollama" in base_url or path == "/":
            resp = httpx.get(base_url, timeout=2)
        else:
            resp = httpx.get(f"{base_url}{path}", timeout=2)
        return resp.status_code == 200
    except (httpx.ConnectError, httpx.TimeoutException):
        return False


def wait_for_health(base_url: str, timeout: int = 30) -> bool:
    """Wait for a service to become healthy."""
    start = time.time()
    while time.time() - start < timeout:
        if check_health(base_url):
            return True
        time.sleep(1)
    return False
