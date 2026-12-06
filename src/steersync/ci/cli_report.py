"""``steersync ci report``: keep one summary note and the gate labels on a merge request (R12).

Runs in a later job than ``ci mr`` (allowed to fail) with ``reports/summary.json`` from its
artifacts. The note is found by its hidden marker and updated in place; the labels are
``<prefix>::passed`` or ``<prefix>::failed``, plus ``<prefix>::overlap`` while another open
proposal changes the same files. The token (``KIRO_GATE_REPORT_TOKEN`` by default) is read
from the environment and never printed. Exit 0 on success, 9 when GitLab fails.
"""

import os
import sys
from pathlib import Path

import click

from steersync import gitlab
from steersync.ci.ci_config import CiConfig, load_ci_config
from steersync.ci.model import Summary
from steersync.ci.overlap import CHECK as OVERLAP_CHECK
from steersync.ci.pipeline import load_target_ci_config
from steersync.ci.report_json import summary_from_json
from steersync.ci.report_note import render_note
from steersync.config import Config, load_config
from steersync.errors import GitLabError, SteersyncError

REPORT_TOKEN_ENV = "KIRO_GATE_REPORT_TOKEN"  # noqa: S105 - the variable name, not a token


def labels_for(summary: Summary, prefix: str) -> tuple[list[str], list[str]]:
    """The labels to add and to remove for ``summary``."""
    passed, failed, overlap = f"{prefix}::passed", f"{prefix}::failed", f"{prefix}::overlap"
    add, remove = ([passed], [failed]) if summary.exit_code == 0 else ([failed], [passed])
    overlapping = any(f.check == OVERLAP_CHECK and f.level == "warning" for f in summary.findings)
    (add if overlapping else remove).append(overlap)
    return add, remove


def _target_ref(ctx: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    """A target branch name from CI_MERGE_REQUEST_TARGET_BRANCH_NAME is read as origin/."""
    if value and ctx.get_parameter_source("target_ref") == click.core.ParameterSource.ENVIRONMENT:
        return f"origin/{value}"
    return value


def _load_config(ctx: click.Context) -> Config:
    explicit = ctx.find_root().params.get("config_path")
    return load_config(workspace_root=None, env=os.environ, explicit=explicit)


def _ci_config(config: Config, repo: Path, target_ref: str | None) -> CiConfig:
    """``steersync-ci.yaml`` from the target branch (R15); the defaults when unreadable."""
    if target_ref:
        try:
            return load_target_ci_config(config, repo, target_ref)
        except SteersyncError as exc:
            click.echo(f"steersync: warning: {exc}; using the default reporting settings", err=True)
    return load_ci_config(None)


def _default_artifacts_url() -> str | None:
    job = os.environ.get("CI_JOB_URL", "").strip().rstrip("/")
    return f"{job}/artifacts/browse/reports" if job else None


@click.command("report")
@click.option(
    "--summary",
    "summary_path",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    default="reports/summary.json",
    show_default=True,
    help="summary.json written by steersync ci mr.",
)
@click.option(
    "--mr",
    "iid",
    type=click.IntRange(min=1),
    envvar="CI_MERGE_REQUEST_IID",
    required=True,
    help="Merge request IID [env CI_MERGE_REQUEST_IID].",
)
@click.option(
    "--artifacts-url",
    default=None,
    help="Link to the reports [default: $CI_JOB_URL/artifacts/browse/reports].",
)
@click.option(
    "--token-env",
    default=REPORT_TOKEN_ENV,
    show_default=True,
    help="Environment variable holding a token with the api scope.",
)
@click.option(
    "--target-ref",
    envvar="CI_MERGE_REQUEST_TARGET_BRANCH_NAME",
    default=None,
    callback=_target_ref,
    help="Target branch ref to read steersync-ci.yaml from [env "
    "CI_MERGE_REQUEST_TARGET_BRANCH_NAME, as origin/<name>].",
)
@click.option(
    "--repo",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=".",
    show_default=True,
    help="Checkout of the central repository.",
)
@click.pass_context
def report_command(
    ctx: click.Context,
    summary_path: Path,
    iid: int,
    artifacts_url: str | None,
    token_env: str,
    target_ref: str | None,
    repo: Path,
) -> None:
    """Create or update the gate's summary note on a merge request and set its labels."""
    try:
        summary = summary_from_json(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.BadParameter(str(exc), param_hint="--summary") from exc
    try:
        config = _load_config(ctx)
    except SteersyncError as exc:
        click.echo(f"steersync: error: {exc}", err=True)
        sys.exit(exc.exit_code)
    reporting = _ci_config(config, repo, target_ref).reporting
    body = render_note(
        summary,
        marker=reporting.note_marker,
        max_findings=reporting.max_findings_in_note,
        artifacts_url=artifacts_url or _default_artifacts_url(),
    )
    add, remove = labels_for(summary, reporting.label_prefix)
    try:
        client = gitlab.client_from_ci_env(os.environ, token_env=token_env, config=config)
        note_id = gitlab.upsert_note(client, iid, body, reporting.note_marker)
        gitlab.set_labels(client, iid, add=add, remove=remove)
    except GitLabError as exc:
        click.echo(f"steersync: error: {exc}", err=True)
        sys.exit(exc.exit_code)
    click.echo(f"summary note {note_id} on !{iid} is up to date; labels: {', '.join(add)}")
