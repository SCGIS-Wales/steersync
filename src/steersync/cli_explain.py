"""``steersync explain``: what a lint rule, a fix or an exit code means and what to do next."""

import json
import sys
from typing import Any

import click

from steersync import rule_docs

EXIT_UNKNOWN = 2


def _rule_lines(doc: rule_docs.RuleDoc) -> list[str]:
    lines = [
        f"{doc.id} ({doc.severity})",
        doc.summary,
        "",
        doc.rationale,
        "",
        "Bad:",
        *(f"  {line}" for line in doc.bad.splitlines()),
        "Good:",
        *(f"  {line}" for line in doc.good.splitlines()),
    ]
    fixes = [fix for fix_id in doc.fixes if (fix := rule_docs.fix_doc(fix_id)) is not None]
    if fixes:
        lines += ["", "Fix with steersync lint --fix:"]
        lines += [f"  {fix.id} ({fix.safety}): {fix.summary}" for fix in fixes]
    else:
        lines += ["", "lint --fix does not repair this; edit the file."]
    return lines


def _rule_json(doc: rule_docs.RuleDoc) -> dict[str, Any]:
    fixes = [fix for fix_id in doc.fixes if (fix := rule_docs.fix_doc(fix_id)) is not None]
    return {
        "kind": "rule",
        **doc._asdict(),
        "fixes": [fix._asdict() for fix in fixes],
    }


def _resolve(identifier: str) -> tuple[dict[str, Any], list[str]] | None:
    if (code := rule_docs.exit_code_doc(identifier)) is not None:
        lines = [f"exit code {code.code} ({code.name})", code.meaning]
        if code.next_step:
            lines.append(f"Next: {code.next_step}")
        return {"kind": "exit-code", **code._asdict()}, lines
    if (rule := rule_docs.rule_doc(identifier)) is not None:
        return _rule_json(rule), _rule_lines(rule)
    if (fix := rule_docs.fix_doc(identifier)) is not None:
        lines = [f"{fix.id} (fix, {fix.safety})", fix.summary]
        if fix.safety == "unsafe":
            lines.append("Apply with: steersync lint --fix --unsafe-fixes")
        elif fix.safety == "safe":
            lines.append("Apply with: steersync lint --fix")
        return {"kind": "fix", **fix._asdict()}, lines
    return None


@click.command("explain")
@click.argument("identifier", required=False)
@click.option("--list", "list_all", is_flag=True, help="List every rule id, fix id and exit code.")
@click.option("--json", "as_json", is_flag=True, help="Print JSON.")
def explain(identifier: str | None, list_all: bool, as_json: bool) -> None:
    """Explain a lint rule id, a fix id or an exit code."""
    if list_all or identifier is None:
        ids = rule_docs.all_ids()
        click.echo(json.dumps(ids, indent=2) if as_json else "\n".join(ids))
        return
    found = _resolve(identifier.strip())
    if found is None:
        message = f"unknown rule id: {identifier}; run steersync explain --list"
        close = rule_docs.suggestions(identifier.strip())
        if close:
            message += f"\ndid you mean: {', '.join(close)}"
        click.echo(f"steersync: error: {message}", err=True)
        sys.exit(EXIT_UNKNOWN)
    data, lines = found
    click.echo(json.dumps(data, indent=2) if as_json else "\n".join(lines))
