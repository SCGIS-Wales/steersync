"""``steersync import`` and ``steersync export``: move rules between Kiro and other agents."""

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import click

from steersync import interop, sync
from steersync.cli_common import _bootstrap
from steersync.config import Config
from steersync.errors import SteersyncError
from steersync.interaction import resolve_interaction
from steersync.lint import lint_paths
from steersync.paths import workspace_collection_dir, workspace_steering_dir


def _relative_to(path: Path, root: Path) -> str:
    resolved, base = path.resolve(), root.resolve()
    if not resolved.is_relative_to(base):
        raise click.ClickException(f"{path} is outside the workspace {base}")
    return resolved.relative_to(base).as_posix()


def _found_from_paths(
    root: Path, paths: Sequence[Path], source: interop.Source | None
) -> list[interop.Found]:
    found: list[interop.Found] = []
    for path in paths:
        relative = _relative_to(path, root)
        kind = source or interop.source_of(relative)
        if kind is None:
            raise click.ClickException(f"cannot tell which agent {relative} is for; pass --from")
        found.append(interop.Found(kind, relative))
    return found


def _autodetect(root: Path, source: interop.Source | None) -> list[interop.Found]:
    if source is not None:
        return interop.find_sources(root, (source,))
    found = interop.find_sources(root)
    present = sorted({f.source for f in found})
    if present:
        click.echo("found rules for: " + ", ".join(present))
    if any(f.source == "agents-md" for f in found):
        click.echo(f"note: {interop.AGENTS_MD_NOTE}")
    return [f for f in found if f.source != "agents-md"]


@click.command("import")
@click.option(
    "--from",
    "source",
    type=click.Choice(interop.SOURCES),
    help="The agent whose rules to convert. Without it every agent found is listed.",
)
@click.argument("paths", nargs=-1, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-y", "--yes", is_flag=True, help="Write without asking.")
@click.option("--dry-run", is_flag=True, help="Show the plan and write nothing.")
@click.option("-f", "--force", is_flag=True, help="Replace steering files that already exist.")
@click.pass_context
def import_command(
    ctx: click.Context,
    source: str | None,
    paths: tuple[Path, ...],
    yes: bool,
    dry_run: bool,
    force: bool,
) -> None:
    """Convert Claude, Cursor, Copilot or AGENTS.md rules into Kiro steering files.

    Without PATH the usual places are searched: CLAUDE.md, .claude/CLAUDE.md,
    .cursor/rules/*.mdc, .cursorrules, .github/copilot-instructions.md and
    .github/instructions/*.instructions.md. Existing steering files are never replaced
    unless --force.
    """
    config, found_root = _bootstrap(ctx)
    root = found_root if found_root is not None else Path.cwd()
    kind = cast(interop.Source | None, source)
    found = _found_from_paths(root, paths, kind) if paths else _autodetect(root, kind)
    if not found:
        click.echo("no rules of another agent found; nothing to import")
        return
    steering_dir = workspace_steering_dir(config, root)
    label = _relative_to(steering_dir, root) if steering_dir.is_relative_to(root) else steering_dir
    plan = interop.plan_import(root, found)
    to_write: list[interop.Conversion] = []
    click.echo(f"plan ({label}):")
    for item in plan:
        exists = (steering_dir / item.target).exists()
        if exists and not force:
            click.echo(f"  = {item.target} already exists; skipped (use --force to replace it)")
            continue
        mark = "~" if exists else "+"
        click.echo(f"  {mark} {item.target}  ({item.inclusion}, from {item.origin})")
        to_write.append(item)
    if not to_write or dry_run:
        click.echo("nothing written")
        return
    mode = resolve_interaction(yes=yes, no_input=False, force=force, dry_run=dry_run, output="text")
    if not yes:
        if not mode.interactive:
            raise click.ClickException("rerun with --yes to write these files")
        if not click.confirm(f"Write {len(to_write)} steering file(s)?", default=True):
            click.echo("nothing written")
            return
    steering_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for item in to_write:
        target = steering_dir / item.target
        target.write_text(item.content, encoding="utf-8")
        written.append(target)
    click.echo(f"wrote {len(written)} steering file(s)")
    report = lint_paths(written, config.lint, root, min_cli_version=config.kiro.min_cli_version)
    for finding in report.errors:
        click.echo(finding.render(), err=True)
    if report.errors:
        click.echo("fix the errors above, then run: steersync lint", err=True)


def _power_name(config: Config, root: Path) -> str:
    try:
        slug = sync.resolve_project(config, workspace_root=root, env=os.environ, remote_url=None)
    except SteersyncError:
        slug = None
    return interop.kebab(slug or root.name) or "kiro-power"


def _write_files(directory: Path, files: dict[str, bytes]) -> None:
    for relative, data in sorted(files.items()):
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


@click.command("export")
@click.option(
    "--to",
    "target",
    type=click.Choice(["power", "agents-md"]),
    required=True,
    help="power: a Kiro power directory. agents-md: one AGENTS.md file.",
)
@click.argument("destination", type=click.Path(path_type=Path))
@click.option("--name", help="Power name (default: derived from the project).")
@click.option("--description", help="Power description.")
@click.option("--dry-run", is_flag=True, help="List the files and write nothing.")
@click.option("-f", "--force", is_flag=True, help="Write into a non empty directory or file.")
@click.pass_context
def export_command(
    ctx: click.Context,
    target: str,
    destination: Path,
    name: str | None,
    description: str | None,
    dry_run: bool,
    force: bool,
) -> None:
    """Write the workspace's Kiro content as a Kiro power or as one AGENTS.md.

    A power gets plugin.json, dev.kiro/steering/, skills/ and mcp.json. An mcp.json with
    a literal secret is refused; use ${VAR} placeholders. agents-md joins the always
    included steering into one file.
    """
    config, found_root = _bootstrap(ctx)
    root = found_root if found_root is not None else Path.cwd()
    steering_dir = workspace_steering_dir(config, root)
    if target == "agents-md":
        text, used = interop.agents_md(steering_dir)
        if not used:
            raise click.ClickException("no always included steering to export")
        click.echo(f"AGENTS.md from {len(used)} steering file(s): {', '.join(used)}")
        if dry_run:
            return
        if destination.exists() and not force:
            raise click.ClickException(f"{destination} exists; use --force to replace it")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")
        click.echo(f"wrote {destination}")
        return
    skills = config.collections.get("skills")
    settings = config.collections.get("settings")
    skills_dir = workspace_collection_dir(skills, root) if skills else None
    settings_dir = workspace_collection_dir(settings, root) if settings else None
    power_name = name or _power_name(config, root)
    try:
        files = interop.power_files(
            name=power_name,
            description=description or f"Kiro steering, skills and MCP servers of {power_name}",
            steering_dir=steering_dir,
            skills_dir=skills_dir,
            mcp_file=(settings_dir or root / ".kiro" / "settings") / "mcp.json",
        )
    except interop.InteropError as exc:
        raise click.ClickException(str(exc)) from exc
    manifest = json.loads(files["plugin.json"])
    click.echo(f"power {manifest['name']} {manifest['version']}: {len(files)} file(s)")
    for relative in sorted(files):
        click.echo(f"  + {relative}")
    if dry_run:
        return
    if destination.is_file():
        raise click.ClickException(f"{destination} is a file; a power is a directory")
    if destination.is_dir() and any(destination.iterdir()) and not force:
        raise click.ClickException(f"{destination} is not empty; use --force to write into it")
    _write_files(destination, files)
    click.echo(f"wrote {destination}")
