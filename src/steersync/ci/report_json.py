"""``summary.json``: the whole gate run as stable, sorted JSON (requirement R12)."""

import json

from steersync.ci.model import Summary


def summary_dict(summary: Summary) -> dict[str, object]:
    return {
        "kind": summary.kind,
        "exit_code": summary.exit_code,
        "checks_run": list(summary.checks_run),
        "findings": [f._asdict() for f in summary.findings],
        "scores": [s._asdict() for s in summary.scores],
        "proposal": summary.proposal._asdict() if summary.proposal else None,
        "changed": list(summary.changed),
    }


def render_summary_json(summary: Summary) -> str:
    return json.dumps(summary_dict(summary), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
