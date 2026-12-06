"""`steersync fleet`: every repository steersync has worked in on this machine.

The group is registered on the main command in :mod:`steersync.cli`. The plain table lives
in :mod:`steersync.fleet_ui` and the full screen application in :mod:`steersync.fleet_app`;
both are imported only when needed, so other commands keep their start up time.
"""

import itertools
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

import click

from steersync import __version__, discovery, fleet_view, registry, sync
from steersync import fleet as fleet_core
from steersync.cli_common import _bootstrap
from steersync.config import Config, load_config
from steersync.errors import SteersyncError
from steersync.fleet_view import ui_mode
from steersync.logging_utils import configure_logging
from steersync.paths import registry_path
from steersync.progress import OnTick
from steersync.retry import RetryEvent

GLOBAL_KEY = "steersync.fleet.include_global"


def _remember_global(ctx: click.Context, _param: click.Parameter, value: bool | None) -> None:
    if value is not None:
        ctx.find_root().meta[GLOBAL_KEY] = value


def global_option[F: Callable[..., object]](func: F) -> F:
    """``--global/--no-global``: the ``~/.kiro`` row (default ``fleet.include_global``, off)."""
    return click.option(
        "--global/--no-global",
        "include_global",
        default=None,
        expose_value=False,
        callback=_remember_global,
        help="Include ~/.kiro (global) as well (default: fleet.include_global, off).",
    )(func)


def wants_global(*, forced: bool = False) -> bool | None:
    """--global or --no-global when given (True when ``forced``), else None (configuration)."""
    if forced:
        return True
    ctx = click.get_current_context(silent=True)
    value = ctx.find_root().meta.get(GLOBAL_KEY) if ctx else None
    return value if isinstance(value, bool) else None


@click.group("fleet", invoke_without_command=True)
@global_option
@click.option(
    "--plain",
    is_flag=True,
    help="Print the status table instead of opening the full screen application.",
)
@click.pass_context
def fleet(ctx: click.Context, plain: bool) -> None:
    """Every repository set up for steersync on this machine: status, push and pull.

    Without a subcommand on a terminal this opens the full screen application; with
    --plain, ui.mode plain, a pipe, TERM=dumb or CI set it prints the status table.
    """
    params = ctx.find_root().params
    # Warnings and errors only by default: per repository INFO lines would drown the table.
    configure_logging(
        params.get("log_level") or "WARNING",
        params.get("log_format") or "text",
        quiet=bool(params.get("quiet")),
    )
    if ctx.invoked_subcommand is None:
        config = _machine_config()
        mode = ui_mode(
            config.ui.mode,
            stdin_tty=sys.stdin.isatty(),
            stdout_tty=sys.stdout.isatty(),
            plain_flag=plain,
            env=os.environ,
        )
        if mode == "tui":
            _application(config)
        else:
            ctx.invoke(fleet_status)


def _machine_config() -> Config:
    try:
        return load_config(workspace_root=None, env=os.environ)
    except SteersyncError:
        return Config()


def _application(config: Config) -> None:
    """Run the full screen application, then print what it did and exit 5 on a failure."""
    import webbrowser  # noqa: PLC0415 - only the application opens merge requests

    from steersync import fleet_app  # noqa: PLC0415 - Textual loads only here
    from steersync.cli_fleet_actions import _summary  # noqa: PLC0415 - imports this module

    env = os.environ
    entries = registry.load(registry_path(env)).paths()
    collected = itertools.count()

    def collect(include_global: bool) -> fleet_core.FleetReport:
        # The first view may use a fresh cache; every later one (r, g, after a batch)
        # reads the central repository again.
        refresh = None if next(collected) == 0 else True
        return fleet_core.collect(entries, env, refresh=refresh, include_global=include_global)

    def run(
        action: fleet_view.Action, row: fleet_core.RepoStatus, on_tick: OnTick
    ) -> fleet_core.Outcome:
        if action == "push":
            return fleet_core.push_one(row, env, on_tick=on_tick)
        return fleet_core.pull_one(row, env, overwrite=action == "overwrite", on_tick=on_tick)

    learned = config.ui.progress.model_copy(
        update={"expected_seconds": sync.expected_seconds(config, env)}
    )
    included = wants_global()
    outcomes = fleet_app.run(
        fleet_app.Deps(
            collect=collect,
            run=run,
            open_url=webbrowser.open,
            copy=None,
            version=__version__,
            home=str(Path.home()),
            ui=config.ui.model_copy(update={"progress": learned}),
            include_global=config.fleet.include_global if included is None else included,
        )
    )
    if outcomes:
        _summary(outcomes, as_json=False)
    if any(o.status == "failed" for o in outcomes):
        sys.exit(EXIT_PARTIAL)


@fleet.command("list")
@click.option("--json", "as_json", is_flag=True, help="Machine readable output.")
def fleet_list(as_json: bool) -> None:
    """List the registered repositories."""
    entries = registry.load(registry_path(os.environ)).entries
    if as_json:
        click.echo(json.dumps([e.model_dump() for e in entries.values()], indent=2))
        return
    if not entries:
        click.echo("no repositories registered yet; run `steersync fleet scan ~/code`")
        return
    for key in sorted(entries):
        entry = entries[key]
        state = "" if registry.is_work_tree(Path(key)) else "  (missing)"
        click.echo(f"{key}  [{entry.source}, last seen {entry.last_seen_at}]{state}")


@fleet.command("add")
@click.argument("paths", nargs=-1, type=click.Path(path_type=Path))
@click.pass_context
def fleet_add(ctx: click.Context, paths: tuple[Path, ...]) -> None:
    """Register repositories (default: the current one)."""
    if not paths:
        _, root = _bootstrap(ctx)
        if root is None:
            raise click.UsageError("not inside a git repository; pass a path")
        paths = (root,)
    bad = [str(p) for p in paths if not registry.is_work_tree(p)]
    if bad:
        raise click.UsageError(f"not a git work tree: {', '.join(bad)}")
    registry.upsert(registry_path(os.environ), paths, "manual")
    for path in paths:
        click.echo(f"registered: {path.resolve()}")


@fleet.command("remove")
@click.argument("paths", nargs=-1, required=True, type=click.Path(path_type=Path))
def fleet_remove(paths: tuple[Path, ...]) -> None:
    """Forget repositories (their files are not touched)."""
    _, removed = registry.remove(registry_path(os.environ), paths)
    for key in removed:
        click.echo(f"removed: {key}")
    missing = len(paths) - len(removed)
    if missing:
        click.echo(f"{missing} path(s) were not registered", err=True)


@fleet.command("prune")
def fleet_prune() -> None:
    """Forget repositories whose folder no longer exists or is no longer a git work tree."""
    _, pruned = registry.prune(registry_path(os.environ))
    for key in pruned:
        click.echo(f"pruned: {key}")
    if not pruned:
        click.echo("nothing to prune")


@fleet.command("scan")
@click.argument("roots", nargs=-1, required=True, type=click.Path(path_type=Path))
@click.option("--max-depth", type=click.IntRange(1, 12), help="Folder levels to search.")
@click.option("--add/--no-add", default=True, show_default=True, help="Register what is found.")
def fleet_scan(roots: tuple[Path, ...], max_depth: int | None, add: bool) -> None:
    """Find and register repositories set up for steersync below ROOTS (--no-add only lists)."""
    env = os.environ
    try:
        config = load_config(workspace_root=None, env=env)
    except SteersyncError as exc:
        raise click.ClickException(str(exc)) from exc
    depth = max_depth or config.fleet.scan_max_depth
    found = discovery.scan(roots, depth)
    for repo in found:
        click.echo(str(repo))
    if add and found:
        registry.upsert(registry_path(env), found, "scan")
    click.echo(
        f"{len(found)} repositor{'y' if len(found) == 1 else 'ies'} found"
        + (" and registered" if add and found else ""),
        err=True,
    )


STATES = (
    "error",
    "diverged",
    "local-ahead",
    "central-ahead",
    "proposed",
    "in-sync",
    "unconfigured",
    "missing",
)
EXIT_PARTIAL = 5


def _report(refresh: bool | None, *, show_progress: bool) -> fleet_core.FleetReport:
    env = os.environ
    entries = registry.load(registry_path(env)).paths()

    def progress(event: tuple[str, str, str]) -> None:
        if show_progress:
            subject, phase, message = event
            click.echo(f"{subject}: {phase} {message}", err=True)

    def retried(event: RetryEvent) -> None:
        click.echo(f"  {event.render()}", err=True)

    return fleet_core.collect(
        entries,
        env,
        refresh=refresh,
        include_global=wants_global(),
        on_event=progress,
        on_retry=retried,
    )


@fleet.command("status")
@click.option("--json", "as_json", is_flag=True, help="Machine readable output.")
@click.option(
    "--refresh/--no-refresh",
    default=None,
    help="Refresh the central repositories first (default: when older than "
    "fleet.refresh_max_age_seconds).",
)
@click.option("--state", "states", multiple=True, type=click.Choice(STATES), help="Only these.")
@global_option
def fleet_status(as_json: bool, refresh: bool | None, states: tuple[str, ...]) -> None:
    """Show what is pushed and what is not for every registered repository."""
    report = _report(refresh, show_progress=not as_json)
    if states:
        report = report.model_copy(
            update={"repositories": tuple(r for r in report.repositories if r.state in states)}
        )
    if as_json:
        click.echo(json.dumps(report.document(), indent=2))
    else:
        from rich.console import Console  # noqa: PLC0415 - interface library, on demand

        from steersync.fleet_ui import render  # noqa: PLC0415

        render(report, Console(highlight=False), home=str(Path.home()))
    if any(r.state == "error" for r in report.repositories):
        sys.exit(EXIT_PARTIAL)


@fleet.command("doctor")
@click.option("--repair", is_flag=True, help="Apply the safe repairs (never touches work trees).")
@click.option("--json", "as_json", is_flag=True, help="Machine readable output.")
def fleet_doctor(repair: bool, as_json: bool) -> None:
    """Check the registry, cache clones, sync records, locks and backups."""
    from steersync import fleet_doctor as doctor  # noqa: PLC0415

    checks = doctor.run(os.environ, repair=repair)
    if as_json:
        click.echo(json.dumps([c._asdict() for c in checks], indent=2))
    else:
        for item in checks:
            mark = "repaired" if item.repaired else "ok" if item.ok else "PROBLEM"
            click.echo(f"{mark:<9} {item.check:<12} {item.subject}: {item.detail}")
    if not all(item.ok for item in checks):
        if not as_json:
            click.echo(
                "problems remain; `steersync fleet doctor --repair` fixes the safe ones", err=True
            )
        sys.exit(EXIT_PARTIAL)
