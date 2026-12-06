"""``steersync search``, ``show`` and ``why``: look around the central repository."""

import json
import os
from pathlib import Path

import click

from steersync import browse, gitops, paths, sync
from steersync.cli_common import _bootstrap, _fail
from steersync.config import Config
from steersync.errors import SteersyncError
from steersync.steering import read_lock

OUTSIDE = "run this inside a git repository or name a file under ~/.kiro"


def _refreshed(config: Config) -> sync.CentralSnapshot:
    """Refresh the cache clone like pull and status do; fall back to the cached copy."""
    env = os.environ
    url = sync.central_url(config)
    with sync.central_lock(config, env, url):
        snapshot = sync.refresh_central(config, env, url)
    if snapshot.offline:
        click.echo("note: the central repository is unreachable; using the cached copy", err=True)
    return snapshot


@click.command("search")
@click.argument("text")
@click.option(
    "-c",
    "--collection",
    "collections",
    multiple=True,
    metavar="NAME",
    help="Only this collection. Repeatable; default is every enabled collection.",
)
@click.option("--global", "global_only", is_flag=True, help="Only the global files.")
@click.option(
    "--project", metavar="SLUG", help="Only this project (for example acme/platform/api)."
)
@click.option("--json", "as_json", is_flag=True, help="Machine readable output.")
@click.pass_context
def search_command(
    ctx: click.Context,
    text: str,
    collections: tuple[str, ...],
    global_only: bool,
    project: str | None,
    as_json: bool,
) -> None:
    """Find TEXT in the central repository, ignoring case."""
    if global_only and project:
        raise click.UsageError("use --global or --project, not both")
    config, _ = _bootstrap(ctx)
    try:
        selected = config.select_collections(collections or None)
        snapshot = _refreshed(config)
    except SteersyncError as exc:
        _fail(exc)
        return
    scope = "global" if global_only else project.strip("/") if project else None
    files = browse.central_files(snapshot.cache_dir, config, selected, scope=scope)
    matches = browse.search(files, text)
    if as_json:
        document = [
            {
                "path": m.location.central_path,
                "collection": m.location.collection,
                "scope": m.location.scope,
                "line": m.line,
                "text": m.text,
            }
            for m in matches
        ]
        click.echo(json.dumps({"commit": snapshot.commit, "matches": document}, indent=2))
        return
    for m in matches:
        location = m.location
        click.echo(
            f"{location.central_path}:{m.line}  [{location.collection}, {location.scope}]  {m.text}"
        )
    click.echo(f"{len(matches)} match(es) in {len(files)} file(s)", err=True)


@click.command("show")
@click.argument("central_path")
@click.option("--json", "as_json", is_flag=True, help="Machine readable output.")
@click.pass_context
def show_command(ctx: click.Context, central_path: str, as_json: bool) -> None:
    """Print a file of the central repository and where it applies.

    CENTRAL_PATH is relative to the central repository, for example
    global/steering/rules.md or projects/acme/platform/api/steering/python.md.
    """
    config, _ = _bootstrap(ctx)
    try:
        snapshot = _refreshed(config)
        file = paths.ensure_within(snapshot.cache_dir, Path(central_path))
    except SteersyncError as exc:
        _fail(exc)
        return
    selected = config.enabled_collections()
    location = browse.locate(central_path, config, selected)
    if location is None or not file.is_file() or file.is_symlink():
        raise click.ClickException(f"{central_path} is not a synced file of the central repository")
    commit = browse.last_commit(
        config, snapshot.cache_dir, location.central_path, gitops.git_environment(os.environ)
    )
    receives = browse.receivers(location, selected[location.collection])
    raw = file.read_bytes()
    try:
        content: str | None = None if b"\0" in raw else raw.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        content = None
    shallow = commit is not None and browse.history_cut_at(snapshot.cache_dir, commit)
    if as_json:
        click.echo(
            json.dumps(
                {
                    "path": location.central_path,
                    "collection": location.collection,
                    "scope": location.scope,
                    "last_commit": commit._asdict() if commit else None,
                    "history_may_be_older": shallow,
                    "received_by": receives,
                    "content": content,
                },
                indent=2,
            )
        )
        return
    click.echo(f"path: {location.central_path}")
    click.echo(f"collection: {location.collection}")
    click.echo(f"scope: {location.scope}")
    if commit is not None:
        note = " (the cache keeps short history; the change may be older)" if shallow else ""
        click.echo(f"last change: {commit.sha} {commit.date} {commit.subject}{note}")
    click.echo(f"received by: {receives}")
    click.echo("---")
    click.echo(content if content is not None else f"(binary file, {len(raw)} bytes)", nl=False)
    if content is not None and not content.endswith("\n"):
        click.echo()


@click.command("why")
@click.argument("local_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--json", "as_json", is_flag=True, help="Machine readable output.")
@click.pass_context
def why_command(ctx: click.Context, local_file: Path, as_json: bool) -> None:
    """Say where a local Kiro file comes from and whether it changed since the last pull."""
    config, root = _bootstrap(ctx)
    env = os.environ
    selected = config.enabled_collections()
    path = local_file.resolve()
    home = paths.kiro_home(env).resolve()
    project: str | None = None
    try:
        if path.is_relative_to(home):
            targets = {n: paths.global_collection_dir(c, env) for n, c in selected.items()}
            lock_path = paths.global_lock_path(config, env)
        elif root is not None:
            project = sync.resolve_project(config, workspace_root=root, env=env, remote_url=None)
            if project is None:
                raise click.ClickException("this repository has no origin remote")
            targets = {n: paths.workspace_collection_dir(c, root) for n, c in selected.items()}
            lock_path = sync.workspace_lock(config, root, env)
        else:
            raise click.ClickException(OUTSIDE)
    except SteersyncError as exc:
        _fail(exc)
        return
    target = browse.match_local(path, selected, targets)
    if target is None:
        raise click.ClickException(f"{local_file} is not part of any enabled collection")
    collection = selected[target.collection]
    central_path = browse.central_path_for(
        config, collection, target.collection, project, target.relative
    )
    central_file: Path | None = None
    try:
        cache_dir = paths.cache_repo_dir(config, env, sync.central_url(config))
        central_file = paths.ensure_within(cache_dir, Path(central_path))
    except SteersyncError:
        central_file = None
    result = browse.provenance(
        path,
        target,
        project=project,
        central_path=central_path,
        lock=read_lock(lock_path),
        central_file=central_file,
    )
    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2))
        return
    click.echo(f"file: {local_file}")
    click.echo(f"collection: {result.collection}")
    click.echo(f"scope: {result.scope}")
    click.echo(f"central path: {result.central_path}")
    if result.commit:
        when = f" on {result.synced_at}" if result.synced_at else ""
        click.echo(f"pulled at: {result.commit[:12]}{when}")
    click.echo(f"state: {browse.STATE_TEXT[result.state]}")
