"""``steersync ci housekeeping``: the scheduled clean up of open proposals (R14).

Runs from a GitLab schedule on the default branch. ``steersync-ci.yaml`` is read from the
commit under test (the default branch), the token (``KIRO_GATE_ADMIN_TOKEN`` by default)
from the environment, and never printed. Writes a Markdown report of every action; exits
0, or 9 when GitLab fails (listing, or any one action).
"""

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import click

from steersync import gitlab
from steersync.ci.cli_common import _fail, _load_config
from steersync.ci.housekeeping import HousekeepingContext, render_report
from steersync.ci.overlap import int_or_none
from steersync.ci.pipeline import load_target_ci_config, run_housekeeping
from steersync.errors import SteersyncError

ADMIN_TOKEN_ENV = "KIRO_GATE_ADMIN_TOKEN"  # noqa: S105 - the variable name, not a token
DEFAULT_REPORT = Path("reports") / "housekeeping.md"


@click.command("housekeeping")
@click.option(
    "--report",
    "report_path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=DEFAULT_REPORT,
    show_default=True,
    help="Markdown report of every action.",
)
@click.option(
    "--repo",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=".",
    show_default=True,
    help="Checkout of the central repository (for steersync-ci.yaml).",
)
@click.option(
    "--token-env",
    default=ADMIN_TOKEN_ENV,
    show_default=True,
    help="Environment variable holding a token with the api scope and Developer role.",
)
@click.option("--dry-run", is_flag=True, help="Plan and report, change nothing.")
@click.pass_context
def housekeeping_command(
    ctx: click.Context, report_path: Path, repo: Path, token_env: str, dry_run: bool
) -> None:
    """Close superseded proposals, warn idle ones and close those still idle (R14)."""
    env = os.environ
    started = datetime.now(UTC)
    try:
        config = _load_config(ctx)
        ci_config = load_target_ci_config(config, repo, "HEAD")
        client = gitlab.client_from_ci_env(env, token_env=token_env, config=config)
        target = env.get("CI_DEFAULT_BRANCH", "").strip() or config.remote.default_branch
        result = run_housekeeping(
            HousekeepingContext(
                config=config,
                ci_config=ci_config,
                client=client,
                target_branch=target,
                project_id=int_or_none(env.get("CI_PROJECT_ID", "")),
                dry_run=dry_run,
            )
        )
    except SteersyncError as exc:
        _fail(exc)
    text = render_report(result, started)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(text, encoding="utf-8", newline="\n")
    failed = sum(1 for o in result.outcomes if o.error)
    count = len(result.outcomes) if dry_run else sum(1 for o in result.outcomes if o.done)
    verb = "planned" if dry_run else "done"
    click.echo(
        f"housekeeping: {result.considered} proposal(s), {count} action(s) {verb}, "
        f"{failed} failed; report: {report_path}"
    )
    for outcome in result.outcomes:
        if outcome.error:
            click.echo(f"steersync: error: !{outcome.action.iid}: {outcome.error}", err=True)
    sys.exit(result.exit_code)
