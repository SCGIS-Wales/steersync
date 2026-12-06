"""``steersync ci``: the CI gate commands for the central Kiro repository.

``ci mr`` gates one merge request and writes its reports. The steersync configuration is
loaded without a workspace, so nothing in the checked out proposal (a ``.kiro/`` folder,
for example) can change it, and ``steersync-ci.yaml`` comes from the target branch (R15).
"""

import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

import click

from steersync.ci.lintgate import local_path
from steersync.ci.model import Finding, Summary
from steersync.ci.pipeline import MrContext, MrResult, evaluate_mr, load_target_ci_config
from steersync.ci.report_codequality import render_code_quality
from steersync.ci.report_json import render_summary_json
from steersync.ci.report_junit import render_junit
from steersync.ci.report_note import EXIT_MEANINGS
from steersync.ci.score import score_mr
from steersync.config import Config, load_config
from steersync.errors import SteersyncError
from steersync.fixes import registry as fix_registry
from steersync.lint_output import to_sarif

DEFAULT_OUT = "reports"
REPORT_FILES = (
    "summary.json",
    "junit.xml",
    "gl-code-quality.json",
    "lint.sarif",
    "scores.json",
    "duplicates.md",
    "fixes.diff",
)


def _target_ref(ctx: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    """A target branch name from CI_MERGE_REQUEST_TARGET_BRANCH_NAME is fetched as origin/."""
    source = ctx.get_parameter_source("target_ref")
    if value and source == click.core.ParameterSource.ENVIRONMENT:
        return f"origin/{value}"
    return value


@click.group("ci")
def ci() -> None:
    """CI gate for the central Kiro repository (merge requests)."""


def _fail(exc: SteersyncError) -> NoReturn:
    click.echo(f"steersync: error: {exc}", err=True)
    sys.exit(exc.exit_code)


def _load_config(ctx: click.Context) -> Config:
    """Packaged defaults, the user or STEERSYNC_CONFIG file and the environment; no workspace."""
    explicit = ctx.find_root().params.get("config_path")
    return load_config(workspace_root=None, env=os.environ, explicit=explicit)


def scores_document(summary: Summary) -> dict[str, object]:
    lowest, mean = score_mr(summary.scores)
    return {
        "lowest": lowest,
        "mean": mean,
        "files": [score._asdict() for score in summary.scores],
    }


def duplicates_markdown(findings: Sequence[Finding]) -> str:
    """A human summary of the duplicate findings (exact, near, repeated rules)."""
    sections = (
        ("duplicate-exact", "Exact duplicates"),
        ("duplicate-near", "Near duplicates (advisory)"),
        ("duplicate-rule", "Repeated rules (advisory)"),
    )
    lines = ["# Duplicates", ""]
    found = False
    for check, title in sections:
        mine = [f for f in findings if f.check == check]
        if not mine:
            continue
        found = True
        lines += [f"## {title}", ""]
        for finding in mine:
            gate = " (gating)" if finding.exit_code else ""
            lines.append(f"- `{finding.path}`{gate}: {finding.message}")
        lines.append("")
    if not found:
        lines += ["No duplicates found.", ""]
    return "\n".join(lines)


def write_reports(result: MrResult, config: Config, out: Path) -> None:
    """Write every report file of a merge request run into ``out``."""
    summary = result.summary
    out.mkdir(parents=True, exist_ok=True)
    catalogue = [
        (fixer.rule_id, safety, fixer.summary)
        for fixer, safety in fix_registry.catalogue(config.lint.fix)
    ]
    sarif = to_sarif(result.lint, result.fixes, catalogue)
    files = {
        "summary.json": render_summary_json(summary),
        "junit.xml": render_junit(summary),
        "gl-code-quality.json": render_code_quality(summary.findings),
        "lint.sarif": json.dumps(sarif, indent=2, ensure_ascii=False) + "\n",
        "scores.json": json.dumps(scores_document(summary), indent=2, sort_keys=True) + "\n",
        "duplicates.md": duplicates_markdown(summary.findings),
        "fixes.diff": "".join(fix.diff for fix in result.fixes),
    }
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8", newline="\n")


def _line(finding: Finding) -> str:
    where = finding.path or "."
    if finding.line is not None:
        where = f"{where}:{finding.line}"
    return f"{finding.check}: {where}: {' '.join(finding.message.split())}"


def text_summary(result: MrResult, config: Config, out: Path) -> str:
    """Each gating finding on one line, the pending fixes, then the verdict."""
    summary = result.summary
    lines = [_line(f) for f in summary.findings if f.exit_code]
    advisory = sum(1 for f in summary.findings if not f.exit_code)
    if advisory:
        lines.append(f"{advisory} advisory finding(s): see {out / 'summary.json'}")
    for fix in result.fixes:
        local = local_path(fix.path, config) or fix.path
        lines.append(f"pending fixes for {fix.path} (run: steersync lint --fix {local}):")
        lines.append(fix.diff.rstrip("\n"))
    if summary.exit_code == 0:
        lines.append("kiro gate: passed")
    else:
        meaning = EXIT_MEANINGS.get(summary.exit_code, "the gate failed")
        lines.append(f"kiro gate: failed (exit {summary.exit_code}: {meaning})")
    return "\n".join(lines)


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


# The other ci commands live in their own modules; registered here so `ci` lists them all.
from steersync.ci.cli_main import (  # noqa: E402
    catalogue_command,
    main_command,
    open_issue_command,
)
from steersync.ci.cli_report import report_command  # noqa: E402

for _command in (report_command, main_command, catalogue_command, open_issue_command):
    ci.add_command(_command)
