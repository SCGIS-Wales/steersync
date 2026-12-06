"""Quality score of one changed file (requirement R11, section 6 rubric). Pure functions.

Every point is traceable: ``FileScore.signals`` holds the points earned per signal, each
between 0 and that signal's weight, and the score is their sum scaled to 0 to 100.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Literal, NamedTuple

from steersync.ci.model import FileScore, Finding
from steersync.steering import parse_front_matter

Grade = Literal["A", "B", "C", "D", "F"]

DEFAULT_WEIGHTS: Mapping[str, int] = {
    "schema": 20,
    "limits": 15,
    "unique_exact": 10,
    "references": 10,
    "scoping": 10,
    "language": 10,
    "uniqueness_near": 5,
    "purpose": 5,
    "examples": 5,
    "readability": 5,
    "ownership": 5,
}

DEFAULT_HEDGE_PHRASES: tuple[str, ...] = (
    "try to",
    "maybe",
    "perhaps",
    "might",
    "possibly",
    "probably",
    "ideally",
    "if possible",
    "where appropriate",
    "as needed",
    "consider",
    "generally",
)

NEAR_DUPLICATE_THRESHOLD = 0.80
HEDGES_PER_100_WORDS_FOR_ZERO = 3.0
PURPOSE_MAX_WORDS = 60

# Signals that only make sense for prose; a JSON file earns them in full.
_PROSE_SIGNALS = ("scoping", "language", "purpose", "examples", "readability", "ownership")


class Rubric(NamedTuple):
    """The quality fields of the CI configuration that the score needs."""

    weights: Mapping[str, int] = DEFAULT_WEIGHTS
    hedge_phrases: tuple[str, ...] = DEFAULT_HEDGE_PHRASES
    always_max_lines: int = 200
    sentence_max_words: int = 25


_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
_LIST_RE = re.compile(r"^\s*([-*+]|\d+[.)])\s+")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_-]*")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")
_WHEN_RE = re.compile(r"\bwhen\b", re.IGNORECASE)


def grade_of(score: int) -> Grade:
    """A from 90, B from 80, C from 70, D from 60, F below."""
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"


def _scaled(weight: int, fraction: float) -> int:
    return round(weight * min(1.0, max(0.0, fraction)))


def _has(findings: Sequence[Finding], path: str, check: str, *, error: bool = False) -> bool:
    return any(
        f.path == path and f.check == check and (not error or f.level == "error") for f in findings
    )


def _prose_lines(body: str) -> list[str]:
    """Lines outside fenced code blocks."""
    lines: list[str] = []
    fenced = False
    for line in body.splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
        elif not fenced:
            lines.append(line)
    return lines


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text)


def _language(lines: list[str], hedges: Sequence[str]) -> float:
    text = " ".join(lines).lower()
    words = len(_words(text))
    if not words:
        return 1.0
    hits = sum(
        len(re.findall(r"(?<![\w-])" + re.escape(h.lower()) + r"(?![\w-])", text))
        for h in hedges
        if h.strip()
    )
    rate = hits * 100 / words
    return 1.0 - rate / HEDGES_PER_100_WORDS_FOR_ZERO


def _purpose(lines: list[str]) -> bool:
    """The first heading is followed by a short paragraph before any list or heading."""
    rest = iter(lines)
    for line in rest:
        if _HEADING_RE.match(line):
            break
    else:
        return False
    paragraph: list[str] = []
    for line in rest:
        if not line.strip():
            if paragraph:
                break
            continue
        if _HEADING_RE.match(line) or _LIST_RE.match(line) or _FENCE_RE.match(line):
            break
        paragraph.append(line)
    count = len(_words(" ".join(paragraph)))
    return 0 < count <= PURPOSE_MAX_WORDS


def _examples(body: str) -> bool:
    for line in body.splitlines():
        if _FENCE_RE.match(line):
            return True
        heading = _HEADING_RE.match(line)
        if heading and "example" in heading.group(1).lower():
            return True
    return False


def _readability(lines: list[str], max_words: int) -> float:
    prose = [
        _LIST_RE.sub("", line)
        for line in lines
        if line.strip() and not _HEADING_RE.match(line) and not line.lstrip().startswith("|")
    ]
    sentences: list[int] = []
    for block in "\n".join(prose).split("\n"):
        for sentence in _SENTENCE_END_RE.split(block):
            count = len(_words(sentence))
            if count:
                sentences.append(count)
    if not sentences or max_words <= 0:
        return 1.0
    mean = sum(sentences) / len(sentences)
    if mean <= max_words:
        return 1.0
    return (2 * max_words - mean) / max_words


def _as_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _ownership(metadata: Mapping[str, Any], today: date) -> bool:
    sources: list[Mapping[str, Any]] = [metadata]
    nested = metadata.get("x-steersync")
    if isinstance(nested, Mapping):
        sources.append(nested)
    for source in sources:
        owner = source.get("owner")
        review = _as_date(source.get("review-by", source.get("review_by")))
        if isinstance(owner, str) and owner.strip() and review is not None and review >= today:
            return True
    return False


def _scoping(
    kind: str, inclusion: str | None, metadata: Mapping[str, Any], text: str, rubric: Rubric
) -> bool:
    if kind == "steering":
        effective = inclusion or metadata.get("inclusion") or "always"
        return effective != "always" or len(text.splitlines()) <= rubric.always_max_lines
    if kind == "skill":
        description = metadata.get("description")
        return isinstance(description, str) and bool(_WHEN_RE.search(description))
    return True


def score_file(
    path: str,
    text: str,
    findings: Sequence[Finding],
    rubric: Rubric,
    *,
    kind: str,
    inclusion: str | None,
    near_similarity: float = 0.0,
    today: date,
) -> FileScore:
    """Score one file with the section 6 rubric.

    ``kind`` is ``steering``, ``skill`` or another collection kind; ``inclusion`` is the
    steering inclusion mode (None reads it from the front matter, Kiro's default being
    ``always``). ``near_similarity`` is the highest similarity to another file (R8).
    JSON files earn the prose signals in full.
    """
    fractions: dict[str, float] = {
        "schema": 0.0 if _has(findings, path, "lint", error=True) else 1.0,
        "limits": 0.0 if _has(findings, path, "kiro-limit") else 1.0,
        "unique_exact": 0.0 if _has(findings, path, "duplicate-exact") else 1.0,
        "references": 0.0 if _has(findings, path, "reference") else 1.0,
        "uniqueness_near": 1.0 if near_similarity < NEAR_DUPLICATE_THRESHOLD else 0.0,
    }
    if path.lower().endswith(".json"):
        fractions.update(dict.fromkeys(_PROSE_SIGNALS, 1.0))
    else:
        front = parse_front_matter(text)
        metadata = front.metadata
        body = front.body
        lines = _prose_lines(body)
        fractions["scoping"] = float(_scoping(kind, inclusion, metadata, text, rubric))
        fractions["language"] = _language(lines, rubric.hedge_phrases)
        fractions["purpose"] = float(_purpose(lines))
        fractions["examples"] = float(_examples(body))
        fractions["readability"] = _readability(lines, rubric.sentence_max_words)
        fractions["ownership"] = float(_ownership(metadata, today))

    signals = {
        key: _scaled(weight, fractions.get(key, 1.0))
        for key, weight in rubric.weights.items()
        if weight > 0
    }
    total = sum(w for w in rubric.weights.values() if w > 0)
    score = round(100 * sum(signals.values()) / total) if total else 100
    return FileScore(path=path, score=score, grade=grade_of(score), signals=signals)


def score_mr(scores: Sequence[FileScore]) -> tuple[int, int]:
    """The lowest and the rounded mean score of the changed files; (100, 100) when none."""
    if not scores:
        return 100, 100
    values = [s.score for s in scores]
    return min(values), round(sum(values) / len(values))
