"""``steersync ci main``, ``ci catalogue`` and ``ci open-issue``: the default branch (R13).

``ci main`` runs R2 to R7 over the whole tree of the default branch and writes the same
reports as ``ci mr``; ``ci catalogue`` publishes ``INDEX.json``, ``INDEX.md`` and
``scores.json``; ``ci open-issue`` opens (or adds a note to) the one issue that says the
default branch is red. The steersync configuration is loaded without a workspace and
``steersync-ci.yaml`` comes from the commit under test (R15).
"""

import json
import os
import sys
from pathlib import Path

import click

from steersync import gitlab
from steersync.ci.catalogue import build_catalogue, render_index_json, render_index_markdown
from steersync.ci.ci_config import CiConfig
from steersync.ci.cli_common import (
    DEFAULT_OUT,
    _fail,
    _load_config,
    scores_document,
    text_summary,
    write_reports,
)
from steersync.ci.pipeline import MainContext, evaluate_main, load_target_ci_config
from steersync.ci.report_json import summary_from_json
from steersync.config import Config
from steersync.errors import SteersyncError

DEFAULT_PUBLIC = "public"
DEFAULT_ISSUE_TOKEN_ENV = "KIRO_GATE_ADMIN_TOKEN"  # noqa: S105 - the variable name
SUMMARY_FILE = Path("reports") / "summary.json"
MAX_ISSUE_FINDINGS = 20

_out_option = click.option(
    "--out",
    type=click.Path(path_type=Path, file_okay=False),
    default=DEFAULT_OUT,
    show_default=True,
    help="Directory for the reports.",
)
_repo_option = click.option(
    "--repo",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=".",
    show_default=True,
    help="Checkout of the central repository.",
)


@click.command("main")
@_out_option
@_repo_option
@click.pass_context
def main_command(ctx: click.Context, out: Path, repo: Path) -> None:
    """Gate the default branch: layout, junk, secrets, lint, Kiro limits and exact
    duplicates over the whole tree at HEAD. Exits with the lowest failing code."""
    try:
        config = _load_config(ctx)
        result = evaluate_main(MainContext(config=config, repo=repo))
    except SteersyncError as exc:
        _fail(exc)
    write_reports(result, config, out)
    click.echo(text_summary(result, config, out))
    sys.exit(result.summary.exit_code)


@click.command("catalogue")
@click.option(
    "--out",
    type=click.Path(path_type=Path, file_okay=False),
    default=DEFAULT_PUBLIC,
    show_default=True,
    help="Directory for INDEX.json, INDEX.md and scores.json.",
)
@_repo_option
@click.option("--ref", default="HEAD", show_default=True, help="Commit to catalogue.")
@click.pass_context
def catalogue_command(ctx: click.Context, out: Path, repo: Path, ref: str) -> None:
    """Publish the catalogue of every Kiro file on the default branch: INDEX.json,
    INDEX.md and scores.json."""
    try:
        config = _load_config(ctx)
        catalogue = build_catalogue(MainContext(config=config, repo=repo, ref=ref))
    except SteersyncError as exc:
        _fail(exc)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "INDEX.json": render_index_json(catalogue),
        "INDEX.md": render_index_markdown(catalogue),
        "scores.json": json.dumps(
            scores_document(catalogue.scan.result.summary), indent=2, sort_keys=True
        )
        + "\n",
    }
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8", newline="\n")
    click.echo(f"catalogue: {len(catalogue.entries)} file(s) written to {out}")


def _summary_lines(path: Path) -> list[str]:
    """A short account of ``reports/summary.json``; nothing when it is missing or invalid."""
    try:
        summary = summary_from_json(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return []
    gating = [f for f in summary.findings if f.exit_code]
    lines = [
        "",
        (
            f"Exit code {summary.exit_code}: {len(gating)} gating finding(s), "
            f"{len(summary.findings) - len(gating)} advisory."
        ),
    ]
    if gating:
        lines.append("")
    for finding in gating[:MAX_ISSUE_FINDINGS]:
        message = " ".join(finding.message.split())
        lines.append(f"- `{finding.check}` `{finding.path or '.'}`: {message}")
    if len(gating) > MAX_ISSUE_FINDINGS:
        lines.append(f"- ... and {len(gating) - MAX_ISSUE_FINDINGS} more (see the artifacts)")
    return lines


def issue_body(pipeline: str, commit: str, summary: Path) -> str:
    lines = [
        "The pipeline of the default branch failed.",
        "",
        f"- Pipeline: {pipeline}",
        f"- Commit: `{commit or 'unknown'}`",
        *_summary_lines(summary),
        "",
        (
            "Fix the default branch with a merge request; this issue gets a note for every "
            "further failure until it is closed."
        ),
    ]
    return "\n".join(lines) + "\n"


@click.command("open-issue")
@click.option("--pipeline", required=True, help="URL of the failed pipeline.")
@click.option("--title", default=None, help="Issue title (default names the branch).")
@click.option(
    "--token-env",
    default=DEFAULT_ISSUE_TOKEN_ENV,
    show_default=True,
    help="Environment variable holding a token with the api scope.",
)
@click.option(
    "--summary",
    type=click.Path(path_type=Path, dir_okay=False),
    default=SUMMARY_FILE,
    show_default=True,
    help="summary.json of the failed run, quoted when present.",
)
@_repo_option
@click.pass_context
def open_issue_command(
    ctx: click.Context,
    pipeline: str,
    title: str | None,
    token_env: str,
    summary: Path,
    repo: Path,
) -> None:
    """Open, or add a note to, the one issue that says the default branch is red.

    The label is ``<reporting.label_prefix>-main-red``. Exits 9 when GitLab fails."""
    env = os.environ
    try:
        config = _load_config(ctx)
        label = f"{_label_prefix(config, repo)}-main-red"
        branch = env.get("CI_DEFAULT_BRANCH", "").strip() or config.remote.default_branch
        client = gitlab.client_from_ci_env(env, token_env=token_env, config=config)
        iid = gitlab.create_or_update_issue(
            client,
            title=title or f"Kiro gate: the {branch} branch is red",
            body=issue_body(pipeline, env.get("CI_COMMIT_SHA", "").strip(), summary),
            label=label,
        )
    except SteersyncError as exc:
        _fail(exc)
    click.echo(f"issue #{iid} ({label}) updated for {pipeline}")


def _label_prefix(config: Config, repo: Path) -> str:
    """``reporting.label_prefix`` of ``steersync-ci.yaml`` at HEAD; the default when the
    tree cannot be read, so a broken branch still gets its issue."""
    try:
        ci_config = load_target_ci_config(config, repo, "HEAD")
    except SteersyncError as exc:
        click.echo(f"steersync: warning: {exc}; using the default label prefix", err=True)
        ci_config = CiConfig()
    return ci_config.reporting.label_prefix
