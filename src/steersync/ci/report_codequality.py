"""GitLab Code Quality report (requirement R12). Pure renderer."""

import hashlib
import json
import re
from collections.abc import Iterable

from steersync.ci.model import Finding

SEVERITY = {"error": "major", "warning": "minor", "note": "info"}
SECRET_SEVERITY = "critical"  # noqa: S105 - a severity name, not a secret


def normalise_message(message: str) -> str:
    """Lower case, digits replaced by ``0``, whitespace collapsed: stable across runs."""
    return " ".join(re.sub(r"\d+", "0", message.lower()).split())


def fingerprint(finding: Finding) -> str:
    """SHA 256 of check name, path and normalised message; the line number is left out."""
    parts = (finding.check, finding.path or ".", normalise_message(finding.message))
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def severity_of(finding: Finding) -> str:
    return SECRET_SEVERITY if finding.secret else SEVERITY[finding.level]


def render_code_quality(findings: Iterable[Finding]) -> str:
    """A GitLab Code Quality JSON array. Findings with the same fingerprint appear once."""
    issues: list[dict[str, object]] = []
    seen: set[str] = set()
    for finding in findings:
        print_ = fingerprint(finding)
        if print_ in seen:
            continue
        seen.add(print_)
        issues.append(
            {
                "description": finding.message,
                "check_name": finding.check,
                "fingerprint": print_,
                "severity": severity_of(finding),
                "location": {
                    "path": finding.path or ".",
                    "lines": {"begin": finding.line or 1},
                },
            }
        )
    return json.dumps(issues, indent=2, ensure_ascii=False) + "\n"
