"""``steersync ci``: the CI gate commands for the central Kiro repository.

``ci mr`` gates one merge request and writes its reports. The steersync configuration is
loaded without a workspace, so nothing in the checked out proposal (a ``.kiro/`` folder,
for example) can change it, and ``steersync-ci.yaml`` comes from the target branch (R15).
"""

import sys
from pathlib import Path

import click

from steersync.ci.cli_common import (
    DEFAULT_OUT,
    _fail,
    _load_config,
    text_summary,
    write_reports,
)
from steersync.ci.cli_housekeeping import housekeeping_command
from steersync.ci.cli_main import catalogue_command, main_command, open_issue_command
from steersync.ci.cli_report import report_command
from steersync.ci.pipeline import MrContext, evaluate_mr, load_target_ci_config
from steersync.errors import SteersyncError


def _target_ref(ctx: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    """A target branch name from CI_MERGE_REQUEST_TARGET_BRANCH_NAME is fetched as origin/."""
    source = ctx.get_parameter_source("target_ref")
    if value and source == click.core.ParameterSource.ENVIRONMENT:
        return f"origin/{value}"
    return value


@click.group("ci")
def ci() -> None:
    """CI gate for the central Kiro repository (merge requests)."""


@ci.command("mr")
@click.option(
    "--base",
    envvar="CI_MERGE_REQUEST_DIFF_BASE_SHA",
    required=True,
    help="Merge base of the merge request [env CI_MERGE_REQUEST_DIFF_BASE_SHA].",
)
@click.option(
    "--target-ref",
    envvar="CI_MERGE_REQUEST_TARGET_BRANCH_NAME",
    required=True,
    callback=_target_ref,
    help="Target branch ref, e.g. origin/main [env CI_MERGE_REQUEST_TARGET_BRANCH_NAME, "
    "as origin/<name>].",
)
@click.option(
    "--source-branch",
    envvar="CI_MERGE_REQUEST_SOURCE_BRANCH_NAME",
    required=True,
    help="Source branch name [env CI_MERGE_REQUEST_SOURCE_BRANCH_NAME].",
)
@click.option("--head", default="HEAD", show_default=True, help="Proposal head commit.")
@click.option(
    "--out",
    type=click.Path(path_type=Path, file_okay=False),
    default=DEFAULT_OUT,
    show_default=True,
    help="Directory for the reports.",
)
@click.option(
    "--repo",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=".",
    show_default=True,
    help="Checkout of the central repository.",
)
@click.pass_context
def mr(
    ctx: click.Context,
    base: str,
    target_ref: str,
    source_branch: str,
    head: str,
    out: Path,
    repo: Path,
) -> None:
    """Gate one merge request: scope, layout, junk, secrets, lint, limits, staleness,
    duplicates and quality. Exits with the lowest failing code (0 when it passes)."""
    try:
        config = _load_config(ctx)
        ci_config = load_target_ci_config(config, repo, target_ref)
        result = evaluate_mr(
            MrContext(
                config=config,
                repo=repo,
                base=base,
                target_ref=target_ref,
                source_branch=source_branch,
                head=head,
                env=None,
                ci_config=ci_config,
            )
        )
    except SteersyncError as exc:
        _fail(exc)
    write_reports(result, config, out)
    click.echo(text_summary(result, config, out))
    sys.exit(result.summary.exit_code)


for _command in (
    report_command,
    main_command,
    catalogue_command,
    open_issue_command,
    housekeeping_command,
):
    ci.add_command(_command)
