"""Helpers shared by the ``steersync ci`` commands: configuration, failures and reports."""

import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

import click

from steersync.ci.lintgate import local_path
from steersync.ci.model import Finding, Summary
from steersync.ci.pipeline import MrResult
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
