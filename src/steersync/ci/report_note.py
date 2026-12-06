"""The merge request summary note (requirement R12). Pure renderer.

The note starts with a hidden marker so a later run can find it and update it in place.
"""

import re

from steersync.ci.model import EXIT_BEHIND, EXIT_DUPLICATE, EXIT_LINT, EXIT_SCOPE, Summary
from steersync.ci.score import grade_of, score_mr

EXIT_MEANINGS = {
    3: "a git operation failed",
    EXIT_LINT: "lint, format or Kiro limit errors",
    9: "a GitLab API call failed",
    EXIT_SCOPE: "scope, layout, junk or secret problems",
    EXIT_BEHIND: "the proposal is behind the target branch or conflicts with it",
    EXIT_DUPLICATE: "a file duplicates another file exactly",
}


def marker_comment(marker: str) -> str:
    return f"<!-- {marker} -->"


def find_marker(body: str, marker: str) -> bool:
    """Whether a note body carries the hidden marker (spacing inside the comment ignored)."""
    pattern = r"<!--\s*" + re.escape(marker.strip()) + r"\s*-->"
    return re.search(pattern, body) is not None


def _cell(text: str) -> str:
    """Make text safe inside one Markdown table cell, rendering no HTML."""
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace("\\", "\\\\").replace("|", "\\|").replace("`", "'")
    return " ".join(text.split())


def _url(url: str) -> str:
    return url.strip().replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _verdict(summary: Summary) -> str:
    gating = sum(1 for f in summary.findings if f.exit_code)
    advisory = len(summary.findings) - gating
    if summary.exit_code == 0:
        extra = f" with {advisory} advisory finding(s)" if advisory else ""
        return f"**steersync CI gate passed**{extra}."
    meaning = EXIT_MEANINGS.get(summary.exit_code, "the gate failed")
    return (
        f"**steersync CI gate failed** with exit code {summary.exit_code}: {meaning} "
        f"({gating} gating, {advisory} advisory finding(s))."
    )


def render_note(
    summary: Summary, *, marker: str, max_findings: int, artifacts_url: str | None
) -> str:
    """Markdown for the summary note: marker, verdict, findings table and score summary."""
    lines = [marker_comment(marker), "", _verdict(summary)]
    if summary.findings:
        ordered = sorted(summary.findings, key=lambda f: f.exit_code == 0)
        shown = ordered[: max(0, max_findings)]
        lines += ["", "| Check | File | Message |", "|---|---|---|"]
        for finding in shown:
            where = finding.path or "."
            if finding.line is not None:
                where = f"{where}:{finding.line}"
            gate = "" if finding.exit_code else " (advisory)"
            lines.append(
                f"| {_cell(finding.check)}{gate} | `{_cell(where)}` | {_cell(finding.message)} |"
            )
        hidden = len(ordered) - len(shown)
        if hidden:
            lines += ["", f"... and {hidden} more."]
    if artifacts_url:
        lines += ["", f"Full reports: [job artifacts]({_url(artifacts_url)})"]
    if summary.scores:
        lowest, mean = score_mr(summary.scores)
        lines += [
            "",
            (
                f"Quality: lowest {lowest} ({grade_of(lowest)}), "
                f"mean {mean} ({grade_of(mean)}) over {len(summary.scores)} file(s)."
            ),
        ]
    return "\n".join(lines) + "\n"
