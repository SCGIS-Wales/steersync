"""``steersync budget``: what the Kiro configuration costs in context, and what loads every time."""

import json
import os
import sys
from pathlib import Path

import click
from rich import box
from rich.console import Console
from rich.table import Table

from steersync.cli_common import _bootstrap, _fail
from steersync.config import Config
from steersync.context_budget import (
    Kind,
    Limits,
    Scope,
    entries,
    over_budget,
    to_json,
    tokens_text,
)
from steersync.errors import LintError, SteersyncError
from steersync.paths import global_collection_dir, kiro_home, workspace_collection_dir
from steersync.steering import FileSpec, discover_files

# The collections whose files Kiro reads as context, and how each is counted.
COLLECTION_KINDS: dict[str, Kind] = {
    "steering": "steering",
    "skills": "skill",
    "agents": "agent",
    "agents-md": "agents-md",
}
NONE = "·"


def _limits(config: Config) -> Limits:
    budgets = config.lint.budgets
    return Limits(budgets.chars_per_token, budgets.skill_tokens, budgets.skill_lines)


def _prefix(directory: Path, base: Path) -> str:
    try:
        relative = directory.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return f"{directory}/"
    return "" if relative == "." else f"{relative}/"


def _scope(config: Config, name: str, base: Path, *, use_global: bool) -> Scope:
    limits = _limits(config)
    found = []
    enabled = config.enabled_collections()
    for collection_name, kind in COLLECTION_KINDS.items():
        collection = enabled.get(collection_name)
        if collection is None:
            continue
        directory = (
            global_collection_dir(collection, os.environ)
            if use_global
            else workspace_collection_dir(collection, base)
        )
        if directory is None or not directory.is_dir():
            continue
        spec = FileSpec(collection.include, collection.exclude, collection.max_depth)
        snapshot = {
            path.relative_to(directory).as_posix(): path.read_bytes()
            for path in discover_files(directory, spec)
        }
        found.extend(entries(kind, snapshot, prefix=_prefix(directory, base), limits=limits))
    return Scope(name, str(base), tuple(found))


def _table(scope: Scope, limits: Limits) -> Table:
    grid = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        header_style="bold",
        caption=f"~ marks an estimate: characters / {limits.chars_per_token}",
    )
    grid.add_column("File", overflow="fold")
    grid.add_column("Kind", no_wrap=True)
    grid.add_column("Loaded", no_wrap=True)
    grid.add_column("~Tokens", justify="right", no_wrap=True)
    grid.add_column("~Every request", justify="right", no_wrap=True)
    for entry in scope.entries:
        every = f"~{entry.always_tokens:,}" if entry.always_tokens else NONE
        grid.add_row(entry.path, entry.kind, entry.loading, f"~{entry.tokens:,}", every)
    return grid


def _render(scopes: list[Scope], limits: Limits, console: Console) -> None:
    for scope in scopes:
        console.print(f"{scope.name}  {scope.root}", markup=False, soft_wrap=True)
        if not scope.entries:
            console.print("  no steering, skills, agents or AGENTS.md files", markup=False)
        else:
            console.print(_table(scope, limits))
        for entry in scope.entries:
            for flag in entry.flags:
                console.print(f"  ! {entry.path}: {flag}", markup=False, soft_wrap=True)
        console.print(
            f"Loaded on every request ({scope.name}): {tokens_text(scope.always_tokens, limits)}",
            markup=False,
        )
        console.print()
    if len(scopes) > 1:
        total = sum(scope.always_tokens for scope in scopes)
        console.print(
            f"Loaded on every request in total: {tokens_text(total, limits)}", markup=False
        )


@click.command("budget")
@click.option("--global", "use_global", is_flag=True, help="Include ~/.kiro (global) as well.")
@click.option(
    "--max-always",
    type=click.IntRange(min=0),
    help="Exit 4 when more than this many estimated tokens load on every request.",
)
@click.option("--json", "as_json", is_flag=True, help="Machine readable output.")
@click.pass_context
def budget(ctx: click.Context, use_global: bool, max_always: int | None, as_json: bool) -> None:
    """Estimate how much context the steering, skills, agents and AGENTS.md files take.

    Lists every file with its estimated tokens (characters / 4) and whether Kiro loads it
    on every request or on demand. Advisory: exits 0 unless --max-always is exceeded.
    """
    config, root = _bootstrap(ctx)
    if root is None and not use_global:
        _fail(SteersyncError("not inside a git repository; run it in one, or use --global"))
    scopes: list[Scope] = []
    if root is not None:
        scopes.append(_scope(config, "workspace", root, use_global=False))
    if use_global:
        scopes.append(_scope(config, "global", kiro_home(os.environ), use_global=True))
    limits = _limits(config)
    if as_json:
        click.echo(json.dumps(to_json(scopes, limits, max_always=max_always), indent=2))
    else:
        _render(scopes, limits, Console(highlight=False))
    if over_budget(scopes, max_always):
        if not as_json:
            total = sum(scope.always_tokens for scope in scopes)
            click.echo(
                f"over budget: {tokens_text(total, limits)} load on every request; "
                f"the limit is {max_always:,}",
                err=True,
            )
        sys.exit(LintError.exit_code)
