import json
import xml.etree.ElementTree as ET

from steersync.ci.model import FileScore, Finding, Proposal, Summary
from steersync.ci.report_codequality import fingerprint, normalise_message, render_code_quality
from steersync.ci.report_json import render_summary_json
from steersync.ci.report_junit import render_junit
from steersync.ci.report_note import find_marker, render_note

MARKER = "steersync-ci:report v1"

SCOPE = Finding("scope", "projects/other/a.md", "error", 'outside <scope> & "x"', 20)
NEAR = Finding("duplicate-near", "projects/app/b.md", "warning", "85% similar to c.md", 0, 3)
SECRET = Finding("secret", "projects/app/c.md", "error", "token found | here", 20, 7, True)
NOTE = Finding("overlap", None, "note", "also changed in !12")


def summary(**kw: object) -> Summary:
    args: dict[str, object] = {
        "kind": "mr",
        "exit_code": 20,
        "findings": (SCOPE, NEAR, SECRET, NOTE),
        "checks_run": ("scope", "layout", "secret", "duplicate-near"),
    }
    args.update(kw)
    return Summary(**args)  # type: ignore[arg-type]


# JUnit


def _parse(text: str) -> ET.Element:
    """Parse our own renderer's output (trusted, no entities)."""
    return ET.fromstring(text)  # noqa: S314


def test_junit_one_case_per_check() -> None:
    xml = render_junit(summary())
    root = _parse(xml.split("\n", 1)[1])
    assert root.tag == "testsuite"
    assert root.get("name") == "steersync-ci"
    cases = {c.get("name"): c for c in root.findall("testcase")}
    assert list(cases) == ["scope", "layout", "secret", "duplicate-near", "overlap"]
    assert root.get("tests") == "5"
    assert root.get("failures") == "2"
    assert cases["layout"].find("failure") is None
    failure = cases["scope"].find("failure")
    assert failure is not None
    assert failure.get("message") == "1 finding(s), exit code 20"
    assert 'outside <scope> & "x"' in (failure.text or "")
    near = cases["duplicate-near"]
    assert near.find("failure") is None
    assert "projects/app/b.md:3" in (near.findtext("system-out") or "")
    assert "[note] .: also changed" in (cases["overlap"].findtext("system-out") or "")


def test_junit_strips_characters_xml_cannot_carry() -> None:
    bad = Finding("lint", "a\x00.md", "error", "bell\x07", 4)
    xml = render_junit(summary(findings=(bad,), checks_run=("lint",)))
    root = _parse(xml.split("\n", 1)[1])
    assert "�" in (root.findtext("testcase/failure") or "")


def test_junit_empty_run() -> None:
    root = _parse(render_junit(summary(findings=(), checks_run=())).split("\n", 1)[1])
    assert root.get("tests") == "0"
    assert root.get("failures") == "0"


# Code Quality


def test_code_quality_shape_and_severity() -> None:
    issues = json.loads(render_code_quality([SCOPE, NEAR, SECRET, NOTE]))
    assert [i["severity"] for i in issues] == ["major", "minor", "critical", "info"]
    assert issues[0] == {
        "description": SCOPE.message,
        "check_name": "scope",
        "fingerprint": fingerprint(SCOPE),
        "severity": "major",
        "location": {"path": "projects/other/a.md", "lines": {"begin": 1}},
    }
    assert issues[1]["location"]["lines"]["begin"] == 3
    assert issues[3]["location"]["path"] == "."


def test_fingerprint_ignores_line_digits_case_and_spacing() -> None:
    a = Finding("lint", "a.md", "error", "Line  12 is too long", 4, 12)
    b = Finding("lint", "a.md", "error", "line 99 is\ttoo long", 4, 99)
    c = Finding("lint", "b.md", "error", "line 99 is too long", 4, 99)
    assert normalise_message(a.message) == "line 0 is too long"
    assert fingerprint(a) == fingerprint(b)
    assert fingerprint(a) != fingerprint(c)
    assert len(json.loads(render_code_quality([a, b, c]))) == 2


def test_code_quality_empty() -> None:
    assert json.loads(render_code_quality([])) == []


# Note


def test_note_failed() -> None:
    body = render_note(summary(), marker=MARKER, max_findings=50, artifacts_url=None)
    assert body.startswith(f"<!-- {MARKER} -->\n")
    assert find_marker(body, MARKER)
    assert "failed** with exit code 20: scope, layout, junk or secret" in body
    assert "(2 gating, 2 advisory finding(s))" in body
    assert 'outside &lt;scope&gt; &amp; "x"' in body
    assert "token found \\| here" in body
    assert "`projects/app/c.md:7`" in body
    assert "| duplicate-near (advisory) |" in body
    assert "`.`" in body
    rows = [line for line in body.splitlines() if line.startswith("| ") and "---" not in line]
    assert rows[1].startswith("| scope")  # gating findings first
    assert "more" not in body
    assert "Quality" not in body


def test_note_truncates_and_links_artifacts() -> None:
    body = render_note(
        summary(), marker=MARKER, max_findings=1, artifacts_url="https://ci.example/a (1)"
    )
    assert "... and 3 more." in body
    assert "[job artifacts](https://ci.example/a%20%281%29)" in body


def test_note_passed_with_scores() -> None:
    scores = (FileScore("a.md", 95, "A", {}), FileScore("b.md", 65, "D", {}))
    body = render_note(
        summary(exit_code=0, findings=(NEAR,), scores=scores),
        marker=MARKER,
        max_findings=50,
        artifacts_url=None,
    )
    assert "**steersync CI gate passed** with 1 advisory finding(s)." in body
    assert "Quality: lowest 65 (D), mean 80 (B) over 2 file(s)." in body
    clean = render_note(
        summary(exit_code=0, findings=()), marker=MARKER, max_findings=5, artifacts_url=None
    )
    assert "**steersync CI gate passed**." in clean
    assert "|" not in clean


def test_note_unknown_exit_code() -> None:
    body = render_note(summary(exit_code=99), marker=MARKER, max_findings=0, artifacts_url=None)
    assert "exit code 99: the gate failed" in body
    assert "... and 4 more." in body


def test_find_marker() -> None:
    assert find_marker("x\n<!--steersync-ci:report v1-->", MARKER)
    assert not find_marker("<!-- steersync-ci:report v2 -->", MARKER)
    assert not find_marker("steersync-ci:report v1", MARKER)


# summary.json


def test_summary_json_is_sorted_and_complete() -> None:
    proposal = Proposal("steersync/u/app", "project", "group/app", "u", None)
    text = render_summary_json(
        summary(
            scores=(FileScore("a.md", 90, "A", {"schema": 20}),),
            proposal=proposal,
            changed=("a.md",),
        )
    )
    data = json.loads(text)
    assert list(data) == sorted(data)
    assert data["proposal"]["project"] == "group/app"
    assert data["findings"][2]["secret"] is True
    assert data["scores"][0]["signals"] == {"schema": 20}
    assert data["changed"] == ["a.md"]
    assert json.loads(render_summary_json(summary()))["proposal"] is None
    assert render_summary_json(summary()) == render_summary_json(summary())
