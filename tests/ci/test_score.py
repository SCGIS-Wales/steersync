from datetime import date

import pytest

from steersync.ci.model import FileScore, Finding
from steersync.ci.score import DEFAULT_WEIGHTS, Rubric, grade_of, score_file, score_mr

TODAY = date(2026, 12, 6)
RUBRIC = Rubric()

GOOD = """---
inclusion: always
owner: team-docs
review-by: 2027-06-01
---
# Testing

Write a test for every change. Run the suite before you push.

## Example

```bash
uv run pytest -q
```

- Name tests after the behaviour.
"""


def score(text: str = GOOD, findings: list[Finding] | None = None, **kw: object) -> FileScore:
    args: dict[str, object] = {"kind": "steering", "inclusion": None, "today": TODAY}
    args.update(kw)
    path = str(args.pop("path", "steering/testing.md"))
    return score_file(path, text, findings or [], RUBRIC, **args)  # type: ignore[arg-type]


def test_good_file_scores_full_marks() -> None:
    result = score()
    assert result.score == 100
    assert result.grade == "A"
    assert result.signals == dict(DEFAULT_WEIGHTS)
    assert sum(result.signals.values()) == 100


@pytest.mark.parametrize(
    ("check", "level", "signal"),
    [
        ("lint", "error", "schema"),
        ("kiro-limit", "error", "limits"),
        ("duplicate-exact", "error", "unique_exact"),
        ("reference", "error", "references"),
    ],
)
def test_findings_take_their_signal(check: str, level: str, signal: str) -> None:
    finding = Finding(check, "steering/testing.md", level, "x", 4)  # type: ignore[arg-type]
    result = score(findings=[finding])
    assert result.signals[signal] == 0
    assert result.score == 100 - DEFAULT_WEIGHTS[signal]


def test_lint_warning_and_other_paths_do_not_count() -> None:
    findings = [
        Finding("lint", "steering/testing.md", "warning", "style"),
        Finding("lint", "steering/other.md", "error", "bad"),
        Finding("kiro-limit", None, "error", "too many"),
    ]
    assert score(findings=findings).score == 100


def test_near_duplicate() -> None:
    assert score(near_similarity=0.79).signals["uniqueness_near"] == 5
    assert score(near_similarity=0.80).signals["uniqueness_near"] == 0


def test_long_always_steering_loses_scoping() -> None:
    long = GOOD + "\n".join(f"- rule {i}." for i in range(220)) + "\n"
    assert score(long).signals["scoping"] == 0
    assert score(long, inclusion="fileMatch").signals["scoping"] == 10
    manual = long.replace("inclusion: always", "inclusion: manual")
    assert score(manual).signals["scoping"] == 10
    assert score(manual, inclusion="always").signals["scoping"] == 0


def test_skill_description_needs_when() -> None:
    skill = GOOD.replace("inclusion: always", "description: Run the tests. Use when you push.")
    assert score(skill, kind="skill").signals["scoping"] == 10
    vague = GOOD.replace("inclusion: always", "description: Runs the tests.")
    assert score(vague, kind="skill").signals["scoping"] == 0
    assert score(GOOD, kind="skill").signals["scoping"] == 0
    assert score(vague, kind="agent").signals["scoping"] == 10


def test_hedges_scale_language_down() -> None:
    words = ["word"] * 100
    one = "# T\n\n" + " ".join(["maybe", *words[1:]]) + "\n"
    assert score(one).signals["language"] == 7  # 1 per 100 words: two thirds
    three = "# T\n\n" + " ".join(["maybe", "perhaps", "try to", *words[4:]]) + "\n"
    assert score(three).signals["language"] == 0
    assert score("# T\n\n").signals["language"] == 10
    custom = Rubric(hedge_phrases=("word", " "))
    result = score_file("a.md", one, [], custom, kind="x", inclusion=None, today=TODAY)
    assert result.signals["language"] == 0


def test_hedge_does_not_match_inside_words() -> None:
    text = "# T\n\nThe mighty tester runs.\n"
    assert score(text).signals["language"] == 10


def test_purpose() -> None:
    assert score("# T\n\n- a list first\n").signals["purpose"] == 0
    assert score("No heading at all.\n").signals["purpose"] == 0
    assert score("# T\n## U\n").signals["purpose"] == 0
    long = "# T\n\n" + "word " * 61 + "\n"
    assert score(long).signals["purpose"] == 0
    assert score("# T\n\nShort purpose.\nSecond line.\n\nMore.\n").signals["purpose"] == 5


def test_examples() -> None:
    assert score("# T\n\nText.\n").signals["examples"] == 0
    assert score("# T\n\n## Examples of use\n").signals["examples"] == 5
    assert score("# T\n\n~~~\ncode\n~~~\n").signals["examples"] == 5


def test_readability_scales_down() -> None:
    sentence = " ".join(["word"] * 30) + "."
    text = f"# T\n\n{sentence} {sentence}\n"
    assert score(text).signals["readability"] == 4  # mean 30 of 25: 0.8
    very_long = "# T\n\n" + " ".join(["word"] * 60) + ".\n"
    assert score(very_long).signals["readability"] == 0
    assert score("# T\n").signals["readability"] == 5
    fenced = "# T\n\n```\n" + " ".join(["word"] * 80) + "\n```\n| a | b |\n"
    assert score(fenced).signals["readability"] == 5
    zero = Rubric(sentence_max_words=0)
    assert (
        score_file("a.md", text, [], zero, kind="x", inclusion=None, today=TODAY).signals[
            "readability"
        ]
        == 5
    )


@pytest.mark.parametrize(
    ("meta", "points"),
    [
        ("owner: a\nreview-by: 2027-01-01", 5),
        ("owner: a\nreview_by: '2026-12-06'", 5),
        ("owner: a\nreview-by: 2026-12-05", 0),
        ("owner: a\nreview-by: 2027-01-01T10:00:00", 5),
        ("owner: a\nreview-by: not a date", 0),
        ("owner: a\nreview-by: 5", 0),
        ("review-by: 2027-01-01", 0),
        ("owner: ''\nreview-by: 2027-01-01", 0),
        ("x-steersync:\n  owner: a\n  review-by: 2027-01-01", 5),
        ("x-steersync: plain", 0),
    ],
)
def test_ownership(meta: str, points: int) -> None:
    text = f"---\n{meta}\n---\n# T\n\nText.\n"
    assert score(text).signals["ownership"] == points


def test_json_files_earn_prose_signals() -> None:
    result = score("{}", path="agents/a.json", kind="agent")
    assert result.score == 100


def test_custom_weights_scale_to_100() -> None:
    rubric = Rubric(weights={"schema": 10, "examples": 10, "unknown": 5, "off": 0})
    result = score_file("a.md", "# T\n", [], rubric, kind="x", inclusion=None, today=TODAY)
    assert result.signals == {"schema": 10, "examples": 0, "unknown": 5}
    assert result.score == 60
    empty = score_file("a.md", "", [], Rubric(weights={}), kind="x", inclusion=None, today=TODAY)
    assert (empty.score, empty.signals) == (100, {})


@pytest.mark.parametrize(
    ("value", "grade"),
    [(100, "A"), (90, "A"), (89, "B"), (80, "B"), (70, "C"), (60, "D"), (59, "F"), (0, "F")],
)
def test_grades(value: int, grade: str) -> None:
    assert grade_of(value) == grade


def test_score_mr() -> None:
    scores = [FileScore("a", 90, "A", {}), FileScore("b", 71, "C", {}), FileScore("c", 80, "B", {})]
    assert score_mr(scores) == (71, 80)
    assert score_mr([]) == (100, 100)
