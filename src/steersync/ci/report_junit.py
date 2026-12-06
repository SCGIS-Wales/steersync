"""JUnit XML report: one test case per check (requirement R12). Pure renderer."""

import re
import xml.etree.ElementTree as ET

from steersync.ci.model import Finding, Summary

SUITE_NAME = "steersync-ci"

# Characters XML 1.0 cannot carry at all, even escaped.
_INVALID_XML_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def _clean(text: str) -> str:
    return _INVALID_XML_RE.sub("�", text)


def _line(finding: Finding) -> str:
    where = finding.path or "."
    if finding.line is not None:
        where = f"{where}:{finding.line}"
    return _clean(f"[{finding.level}] {where}: {finding.message}")


def _check_ids(summary: Summary) -> list[str]:
    ids = list(dict.fromkeys(summary.checks_run))
    ids.extend(c for c in dict.fromkeys(f.check for f in summary.findings) if c not in ids)
    return ids


def render_junit(summary: Summary) -> str:
    """One ``<testsuite>`` with a ``<testcase>`` per check that ran.

    A check fails when it has a gating finding (non-zero exit code); its gating findings
    are listed in ``<failure>``. Advisory findings go to ``<system-out>``.
    """
    ids = _check_ids(summary)
    suite = ET.Element("testsuite", name=SUITE_NAME, tests=str(len(ids)), errors="0", skipped="0")
    failures = 0
    for check in ids:
        case = ET.SubElement(suite, "testcase", classname=SUITE_NAME, name=_clean(check))
        mine = [f for f in summary.findings if f.check == check]
        gating = [f for f in mine if f.exit_code]
        advisory = [f for f in mine if not f.exit_code]
        if gating:
            failures += 1
            codes = sorted({f.exit_code for f in gating})
            failure = ET.SubElement(
                case,
                "failure",
                message=_clean(f"{len(gating)} finding(s), exit code {', '.join(map(str, codes))}"),
                type=_clean(check),
            )
            failure.text = "\n".join(_line(f) for f in gating)
        if advisory:
            out = ET.SubElement(case, "system-out")
            out.text = "\n".join(_line(f) for f in advisory)
    suite.set("failures", str(failures))
    body = ET.tostring(suite, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n"
