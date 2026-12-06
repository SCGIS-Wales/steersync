"""Duplicate detection for the CI gate (R7 exact, R8 near and repeated rules).

Pure functions over ``{path: bytes}`` mappings. Exact duplicates compare a SHA 256 of the
normalised text (or of canonical JSON). Near duplicates compare word 5 gram shingles with
Jaccard, through an inverted index over the changed files' shingles, so the cost is linear in
the size of the tree rather than quadratic; texts under ``short_text_words`` words use
``difflib.SequenceMatcher`` instead. Repeated rules are normalised paragraphs of
``rule_min_words`` words or more found in another file.
"""

import difflib
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Container, Mapping
from typing import Literal

from steersync.ci.model import EXIT_DUPLICATE, Finding

Mode = Literal["gate", "advisory", "off"]

_FRONT_MATTER = re.compile(r"\A---[ \t]*\n(?:.*?\n)?---[ \t]*(?:\n|\Z)", re.DOTALL)
_LINK = re.compile(r"!?\[([^\[\]]*)\]\(([^()]*)\)")
_MARKERS = str.maketrans("", "", "#*_`>")
_LINE_PREFIX = re.compile(r"\A\s*(?:[-+]|\d+[.)])(?:\s+|\Z)")
_BLANK_LINE = re.compile(r"\n[ \t]*\n")


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _body(text: str) -> str:
    """LF line endings, front matter removed."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _FRONT_MATTER.sub("", text, count=1)


def _strip_prefix(line: str) -> str:
    while (match := _LINE_PREFIX.match(line)) is not None:
        line = line[match.end() :]
    return line


def _clean(text: str) -> str:
    """Normalise a text whose line endings and front matter are already handled."""
    text = text.translate(_MARKERS)
    while True:
        linked = _LINK.sub(r"\1", text)
        if linked == text:
            break
        text = linked
    lines = (_strip_prefix(line) for line in text.split("\n"))
    return " ".join(" ".join(lines).casefold().split())


def normalise(text: str) -> str:
    """Text reduced to its words: no front matter, Markdown markers, case or layout.

    Idempotent: ``normalise(normalise(t)) == normalise(t)``.
    """
    return _clean(_body(text))


def _canonical_json(data: bytes) -> str | None:
    try:
        obj = json.loads(data)
    except ValueError:
        return None
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def content_key(path: str, data: bytes) -> str:
    """SHA 256 of canonical JSON for ``*.json`` (when valid), else of the normalised text."""
    if path.lower().endswith(".json"):
        canonical = _canonical_json(data)
        if canonical is not None:
            return hashlib.sha256(("json:" + canonical).encode()).hexdigest()
    return hashlib.sha256(("text:" + normalise(_decode(data))).encode()).hexdigest()


def _keys(files: Mapping[str, bytes]) -> dict[str, str]:
    """Content key of every file with content; empty or whitespace-only files are left out."""
    keys: dict[str, str] = {}
    for path, data in files.items():
        if data.strip() and (path.lower().endswith(".json") or normalise(_decode(data))):
            keys[path] = content_key(path, data)
    return keys


def _groups(keys: Mapping[str, str]) -> list[tuple[str, ...]]:
    by_key: dict[str, list[str]] = defaultdict(list)
    for path, key in keys.items():
        by_key[key].append(path)
    return sorted(tuple(sorted(paths)) for paths in by_key.values() if len(paths) > 1)


def exact_groups(files: Mapping[str, bytes]) -> list[tuple[str, ...]]:
    """Sorted groups of two or more paths with the same content key."""
    return _groups(_keys(files))


def _hash_int(value: str) -> int:
    return int.from_bytes(hashlib.blake2b(value.encode(), digest_size=8).digest(), "big")


def _shingles_of_words(words: list[str], k: int) -> frozenset[int]:
    if not words:
        return frozenset()
    if len(words) <= k:
        return frozenset({_hash_int(" ".join(words))})
    return frozenset(_hash_int(" ".join(words[i : i + k])) for i in range(len(words) - k + 1))


def shingles(text: str, k: int = 5) -> frozenset[int]:
    """Stable 64-bit hashes of the word ``k``-grams of the normalised text.

    A text of ``k`` words or fewer gives one shingle; an empty text gives none.
    """
    return _shingles_of_words(normalise(text).split(), k)


def jaccard(a: frozenset[int], b: frozenset[int]) -> float:
    """Size of the intersection over the size of the union (1.0 for two empty sets)."""
    if not a and not b:
        return 1.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def _corpus(changed: Mapping[str, bytes], all_files: Mapping[str, bytes]) -> dict[str, bytes]:
    return {**all_files, **changed}


def _pair(a: str, b: str, changed: Container[str]) -> tuple[str, str]:
    """Order a pair changed-first; when both changed, alphabetically."""
    if b in changed and (a not in changed or b < a):
        return b, a
    return a, b


def _near(
    changed: Mapping[str, bytes],
    corpus: Mapping[str, bytes],
    keys: Mapping[str, str],
    *,
    threshold: float,
    short_text_words: int,
    short_text_ratio: float,
) -> list[tuple[str, str, float]]:
    texts = {p: normalise(_decode(d)) for p, d in corpus.items() if p in keys}
    words = {p: t.split() for p, t in texts.items()}
    targets = [p for p in changed if p in keys]
    found: dict[tuple[str, str], float] = {}

    def record(a: str, b: str, score: float) -> None:
        if keys[a] != keys[b]:
            found[_pair(a, b, changed)] = round(score, 4)

    short = {p for p in texts if len(words[p]) < short_text_words}
    long_targets = [p for p in targets if p not in short]
    # Short changed texts: SequenceMatcher against the other short texts, length bound first.
    for a in (p for p in targets if p in short):
        for b in short:
            if b == a:
                continue
            la, lb = len(texts[a]), len(texts[b])
            if 2 * min(la, lb) / (la + lb) < short_text_ratio:
                continue
            matcher = difflib.SequenceMatcher(None, texts[a], texts[b], autojunk=False)
            if (
                matcher.quick_ratio() >= short_text_ratio
                and (score := matcher.ratio()) >= short_text_ratio
            ):
                record(a, b, score)
    if not long_targets:
        return sorted((a, b, s) for (a, b), s in found.items())
    # Long changed texts: count shared shingles through an inverted index.
    sets = {p: _shingles_of_words(words[p], 5) for p in texts if p not in short}
    index: dict[int, list[str]] = defaultdict(list)
    for a in long_targets:
        for h in sets[a]:
            index[h].append(a)
    for b, b_set in sets.items():
        counts: dict[str, int] = defaultdict(int)
        for h in b_set:
            for a in index.get(h, ()):
                counts[a] += 1
        for a, inter in counts.items():
            if a == b:
                continue
            score = inter / (len(sets[a]) + len(b_set) - inter)
            if score >= threshold:
                record(a, b, score)
    return sorted((a, b, s) for (a, b), s in found.items())


def near_pairs(
    changed: Mapping[str, bytes],
    all_files: Mapping[str, bytes],
    *,
    threshold: float = 0.80,
    short_text_words: int = 40,
    short_text_ratio: float = 0.90,
) -> list[tuple[str, str, float]]:
    """``(changed path, other path, similarity)`` for each changed file similar to another.

    Exact duplicates are left out (``exact_groups`` reports them). A pair of changed files is
    reported once, alphabetically.
    """
    corpus = _corpus(changed, all_files)
    return _near(
        changed,
        corpus,
        _keys(corpus),
        threshold=threshold,
        short_text_words=short_text_words,
        short_text_ratio=short_text_ratio,
    )


def _paragraphs(data: bytes, min_words: int) -> dict[str, str]:
    """Normalised paragraphs of ``min_words`` words or more, keyed by their hash."""
    out: dict[str, str] = {}
    for raw in _BLANK_LINE.split(_body(_decode(data))):
        para = _clean(raw)
        if len(para.split()) >= min_words:
            out.setdefault(hashlib.sha256(para.encode()).hexdigest(), para)
    return out


def _rules(
    changed: Mapping[str, bytes],
    corpus: Mapping[str, bytes],
    keys: Mapping[str, str],
    rule_min_words: int,
) -> list[tuple[str, str, str]]:
    paras = {p: _paragraphs(d, rule_min_words) for p, d in corpus.items()}
    owners: dict[str, list[str]] = defaultdict(list)
    for path, hashes in paras.items():
        for h in hashes:
            owners[h].append(path)
    found: set[tuple[str, str, str]] = set()
    for a in changed:
        for h, para in paras[a].items():
            for b in owners[h]:
                if b == a or (a in keys and keys.get(b) == keys[a]):
                    continue
                first, second = _pair(a, b, changed)
                found.add((first, second, para[:60]))
    return sorted(found)


def repeated_rules(
    changed: Mapping[str, bytes],
    all_files: Mapping[str, bytes],
    *,
    rule_min_words: int = 8,
) -> list[tuple[str, str, str]]:
    """``(changed path, other path, first 60 characters)`` for each shared rule paragraph.

    Paragraphs are blank-line separated and normalised; exact duplicate files are left out.
    """
    corpus = _corpus(changed, all_files)
    return _rules(changed, corpus, _keys(corpus), rule_min_words)


def _exact_message(group: tuple[str, ...], global_dir: str) -> str:
    prefix = global_dir.rstrip("/") + "/"
    in_global = [p for p in group if p.startswith(prefix)]
    others = [p for p in group if not p.startswith(prefix)]
    names = ", ".join(group)
    if in_global and others:
        return (
            f"identical content: {names}. A project file identical to a global file: "
            "delete the project copy, the global one already applies"
        )
    return f"identical content: {names}. Keep one copy; move shared rules to global"


def duplicate_findings(
    changed: Mapping[str, bytes],
    all_files: Mapping[str, bytes],
    *,
    mode: Mode = "gate",
    near_threshold: float = 0.80,
    short_text_words: int = 40,
    short_text_ratio: float = 0.90,
    rule_min_words: int = 8,
    global_dir: str = "global",
) -> list[Finding]:
    """R7 and R8 findings for the changed files against the resulting tree.

    ``mode`` applies to exact duplicates only (``duplicates.exact``): ``gate`` gives errors
    with exit 22, ``advisory`` warnings, ``off`` nothing. Near duplicates are always warnings
    and repeated rules always notes.
    """
    corpus = _corpus(changed, all_files)
    keys = _keys(corpus)
    findings: list[Finding] = []
    if mode != "off":
        gate = mode == "gate"
        for group in _groups(keys):
            touched = [p for p in group if p in changed]
            if touched:
                findings.append(
                    Finding(
                        check="duplicate-exact",
                        path=touched[0],
                        level="error" if gate else "warning",
                        message=_exact_message(group, global_dir),
                        exit_code=EXIT_DUPLICATE if gate else 0,
                    )
                )
    for a, b, score in _near(
        changed,
        corpus,
        keys,
        threshold=near_threshold,
        short_text_words=short_text_words,
        short_text_ratio=short_text_ratio,
    ):
        findings.append(
            Finding(
                check="duplicate-near",
                path=a,
                level="warning",
                message=f"{a} is {score:.0%} similar to {b}; merge them or keep one",
            )
        )
    # One note per changed file and paragraph, however many files share it.
    shared: dict[tuple[str, str], list[str]] = defaultdict(list)
    for a, b, para in _rules(changed, corpus, keys, rule_min_words):
        shared[a, para].append(b)
    for (a, para), others in shared.items():
        where = others[0] if len(others) == 1 else f"{others[0]} and {len(others) - 1} more"
        findings.append(
            Finding(
                check="duplicate-rule",
                path=a,
                level="note",
                message=f'{a} repeats a rule also in {where}: "{para}"; keep it in one place',
            )
        )
    return findings
