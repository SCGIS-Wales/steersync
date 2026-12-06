"""Tests for steersync.ci.dupes (R7 exact duplicates, R8 near duplicates and repeated rules)."""

import json
import random
import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from steersync.ci.dupes import (
    content_key,
    duplicate_findings,
    exact_groups,
    jaccard,
    near_pairs,
    normalise,
    repeated_rules,
    shingles,
)
from steersync.ci.model import EXIT_DUPLICATE, exit_code_of

ASCII_LINE = st.text(
    alphabet=st.characters(min_codepoint=32, max_codepoint=126), max_size=40
).filter(lambda s: not s.startswith("---"))
ASCII_BODY = st.lists(ASCII_LINE, max_size=8)
FRONT_MATTER = st.dictionaries(
    st.text(alphabet="abcdefghij", min_size=1, max_size=5),
    st.text(alphabet="abcdefghij ", max_size=10),
    max_size=3,
)

VOCAB = [f"word{i}" for i in range(400)]


def _words(seed: int, n: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data
    return [rng.choice(VOCAB) for _ in range(n)]


def _doc(words: list[str]) -> bytes:
    return (" ".join(words) + "\n").encode()


def _fm(fields: dict[str, str]) -> str:
    return "---\n" + "".join(f"{k}: {v}\n" for k, v in fields.items()) + "---\n"


# normalise


@given(st.text())
def test_normalise_is_idempotent(text: str) -> None:
    once = normalise(text)
    assert normalise(once) == once


@given(ASCII_BODY)
def test_normalise_ignores_line_endings_and_trailing_whitespace(lines: list[str]) -> None:
    lf = "\n".join(lines)
    assert normalise("\r\n".join(lines)) == normalise(lf)
    assert normalise("\n".join(line + " \t " for line in lines)) == normalise(lf)


@given(ASCII_BODY, FRONT_MATTER, FRONT_MATTER)
def test_normalise_ignores_front_matter(
    lines: list[str], one: dict[str, str], two: dict[str, str]
) -> None:
    body = "\n".join(lines)
    assert normalise(_fm(one) + body) == normalise(_fm(two) + body) == normalise(body)


@given(ASCII_BODY)
def test_normalise_ignores_case(lines: list[str]) -> None:
    body = "\n".join(lines)
    assert normalise(body.upper()) == normalise(body.lower()) == normalise(body)


def test_normalise_drops_markdown_markers() -> None:
    text = (
        "---\ntitle: x\n---\r\n# Heading\n\n> quoted **bold** _it_ `code`\n"
        "- bullet\n* star\n+ plus\n  12. numbered\n3) also\nsee [the docs](http://x/y)\n"
        "![alt text](img.png)\n"
    )
    assert normalise(text) == (
        "heading quoted bold it code bullet star plus numbered also see the docs alt text"
    )


def test_normalise_keeps_inner_hyphens_and_numbers() -> None:
    assert normalise("Use a 2-step build.\nVersion 1.2 is fine") == (
        "use a 2-step build. version 1.2 is fine"
    )


# content keys and exact groups


@given(st.dictionaries(st.text(max_size=5), st.integers(), max_size=6))
def test_json_key_order_does_not_matter(obj: dict[str, int]) -> None:
    forward = json.dumps(obj).encode()
    backward = json.dumps(dict(reversed(list(obj.items()))), indent=2).encode()
    assert content_key("a.json", forward) == content_key("b.json", backward)


def test_invalid_json_falls_back_to_text() -> None:
    assert content_key("a.json", b"{not json") == content_key("b.md", b"{NOT  json\n")
    assert content_key("a.json", b'{"a": 1}') != content_key("a.md", b'{"a": 1}')


def test_exact_groups_ignore_empty_files() -> None:
    files = {
        "a.md": b"# Rule\nAlways test.\n",
        "b.md": b"rule\r\nalways TEST.",
        "c.md": b"other",
        "e1.md": b"",
        "e2.md": b"  \n\t",
        "f1.md": b"---\nx: 1\n---\n",
        "f2.md": b"---\nx: 2\n---\n",
        "j1.json": b"{}",
        "j2.json": b" { } ",
    }
    assert exact_groups(files) == [("a.md", "b.md"), ("j1.json", "j2.json")]


# shingles and jaccard


def test_shingles_are_stable_and_sized() -> None:
    assert shingles("") == frozenset()
    assert len(shingles("one two three")) == 1
    assert len(shingles("a b c d e f g")) == 3
    assert shingles("A b C d E f") == shingles("a b c d e f")
    # Stable across runs: the value does not depend on PYTHONHASHSEED.
    assert shingles("one two three") == shingles("One  two\nthree")
    assert min(shingles("a b c d e f g")) >= 0


def test_jaccard() -> None:
    a, b = frozenset({1, 2, 3}), frozenset({2, 3, 4})
    assert jaccard(a, b) == 0.5
    assert jaccard(frozenset(), frozenset()) == 1.0
    assert jaccard(a, frozenset()) == 0.0


# near duplicates


def _variant(words: list[str], changes: int) -> list[str]:
    """Replace every ``len // changes``-th word, spreading the edits evenly."""
    out = list(words)
    step = len(out) // changes
    for i in range(changes):
        out[i * step + step // 2] = f"edit{i}"
    return out


def test_near_pairs_around_the_threshold() -> None:
    base = _words(1, 300)
    close = _variant(base, 3)  # 15 shingles of 296 lost on each side: ~0.90
    far = _variant(base, 12)  # ~60 lost: ~0.66
    files = {"base.md": _doc(base), "close.md": _doc(close), "far.md": _doc(far)}
    pairs = near_pairs({"close.md": files["close.md"]}, files)
    assert [(a, b) for a, b, _ in pairs] == [("close.md", "base.md")]
    score = pairs[0][2]
    assert 0.8 <= score < 1.0
    a, b = shingles(files["close.md"].decode()), shingles(files["base.md"].decode())
    assert score == pytest.approx(jaccard(a, b), abs=1e-4)
    far_score = jaccard(shingles(files["far.md"].decode()), b)
    assert 0.6 < far_score < 0.8
    ((first, second, got),) = near_pairs({"far.md": files["far.md"]}, files, threshold=0.6)
    assert (first, second) == ("far.md", "base.md")
    assert got == pytest.approx(far_score, abs=1e-4)
    assert near_pairs({"far.md": files["far.md"]}, files) == []


def test_near_pairs_skip_exact_and_report_changed_pairs_once() -> None:
    base = _words(2, 100)
    files = {
        "a.md": _doc(base),
        "b.md": _doc(_variant(base, 1)),
        "copy.md": ("# " + " ".join(base).upper()).encode(),
    }
    pairs = near_pairs({"b.md": files["b.md"], "a.md": files["a.md"]}, files)
    assert [(a, b) for a, b, _ in pairs] == [("a.md", "b.md"), ("b.md", "copy.md")]


def test_near_pairs_short_texts_use_sequence_matcher() -> None:
    files = {
        "a.md": b"Always run the unit tests before you push a branch.",
        "b.md": b"Always run the unit tests before you push any branch.",
        "c.md": b"Prefer small commits with clear messages.",
        "d.md": b"Always.",
    }
    pairs = near_pairs({"a.md": files["a.md"]}, files)
    assert [(a, b) for a, b, _ in pairs] == [("a.md", "b.md")]
    assert pairs[0][2] >= 0.9
    assert near_pairs({"a.md": files["a.md"]}, files, short_text_ratio=0.99) == []
    # Long and short texts are not compared with each other.
    long_files = {"long.md": _doc(_words(3, 100)), **files}
    assert near_pairs({"long.md": long_files["long.md"]}, long_files) == []


def test_near_pairs_ignore_empty_files() -> None:
    files = {"a.md": b"", "b.md": b"   "}
    assert near_pairs(files, files) == []


# repeated rules


RULE = "Never commit secrets, tokens or passwords to the repository at all."


def test_repeated_rules() -> None:
    files = {
        "projects/app/a.md": f"# A\n\nIntro text.\n\n{RULE}\n".encode(),
        "global/b.md": f"# B\n\n- **{RULE.upper()}**\n\nmore\n".encode(),
        "global/c.md": b"# C\n\nshort para\n",
        "projects/app/same.md": f"# A\n\nIntro text.\n\n{RULE}\n".encode(),
    }
    changed = {"projects/app/a.md": files["projects/app/a.md"]}
    hits = repeated_rules(changed, files)
    assert hits == [("projects/app/a.md", "global/b.md", normalise(RULE)[:60])]
    assert repeated_rules(changed, files, rule_min_words=50) == []


# findings


def test_project_file_identical_to_global_file_gates_with_exit_22() -> None:
    text = b"# Testing\n\nRun the tests before every push.\n"
    files = {"global/steering/testing.md": text, "projects/g/app/steering/testing.md": text}
    changed = {"projects/g/app/steering/testing.md": text}
    findings = duplicate_findings(changed, files, mode="gate")
    assert len(findings) == 1
    (f,) = findings
    assert f.check == "duplicate-exact"
    assert f.level == "error"
    assert f.exit_code == EXIT_DUPLICATE == 22
    assert f.path == "projects/g/app/steering/testing.md"
    assert "global/steering/testing.md" in f.message
    assert "projects/g/app/steering/testing.md" in f.message
    assert "delete the project copy" in f.message
    assert exit_code_of(findings) == 22


def test_exact_modes_and_messages() -> None:
    text = b"Same rule text here.\n"
    files = {"projects/a/x.md": text, "projects/b/y.md": b"same RULE text here.", "z.md": b"z"}
    changed = {"projects/a/x.md": text}
    (gate,) = duplicate_findings(changed, files)
    assert gate.exit_code == 22
    assert "keep one copy; move shared rules to global" in gate.message.lower()
    (advisory,) = duplicate_findings(changed, files, mode="advisory")
    assert (advisory.level, advisory.exit_code) == ("warning", 0)
    assert duplicate_findings(changed, files, mode="off") == []
    # Groups that no changed file belongs to are not reported.
    assert duplicate_findings({"z.md": b"z"}, files) == []


def test_near_and_rule_findings_are_advisory() -> None:
    base = _words(4, 200)
    files = {
        "a.md": (_doc(base).decode() + "\n\n" + RULE + "\n").encode(),
        "b.md": (_doc(_variant(base, 2)).decode() + "\n\n" + RULE + "\n").encode(),
    }
    findings = duplicate_findings({"a.md": files["a.md"]}, files)
    assert [f.check for f in findings] == ["duplicate-near", "duplicate-rule"]
    near, rule = findings
    assert (near.level, near.exit_code) == ("warning", 0)
    assert "% similar to b.md" in near.message
    assert (rule.level, rule.exit_code) == ("note", 0)
    assert exit_code_of(findings) == 0


def test_rule_shared_by_many_files_gives_one_note() -> None:
    files = {f"f{i}.md": f"Intro {i}.\n\n{RULE}\n".encode() for i in range(5)}
    findings = duplicate_findings({"f0.md": files["f0.md"]}, files, short_text_ratio=1.0)
    (note,) = (f for f in findings if f.check == "duplicate-rule")
    assert "f1.md and 3 more" in note.message


@pytest.mark.benchmark
def test_fifty_changed_against_two_thousand_files_is_fast() -> None:
    files = {
        f"projects/p{i % 40}/steering/f{i}.md": f"# T\n\n{RULE}\n\n".encode() + _doc(_words(i, 300))
        for i in range(2000)
    }
    changed = {path: files[path] for path in list(files)[:50]}
    start = time.perf_counter()
    findings = duplicate_findings(changed, files)
    elapsed = time.perf_counter() - start
    assert [f.check for f in findings] == ["duplicate-rule"] * 50
    assert elapsed < 15, f"took {elapsed:.1f} s"  # target ~5 s; generous for slow CI
