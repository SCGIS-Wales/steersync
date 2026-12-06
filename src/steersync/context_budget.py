"""How much of Kiro's context window the configuration takes, and how much of it every time.

Pure functions over file contents. Token counts are estimates: steersync has no
tokeniser, so a figure is the number of characters divided by
``lint.budgets.chars_per_token`` (4 by default), rounded up. Labels say so wherever a
figure is shown.

What Kiro loads on every request:

* steering with ``inclusion: always``, or with no inclusion (Kiro's default);
* every ``AGENTS.md``;
* the ``name`` and ``description`` of each skill and of ``auto`` steering.

Everything else is loaded on demand: ``fileMatch``, ``manual`` and ``auto`` steering
bodies, skill bodies, and Markdown agents (when that agent is chosen).
"""

import math
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath
from typing import Any, Literal, NamedTuple

from steersync.steering import parse_front_matter

Kind = Literal["steering", "skill", "agent", "agents-md"]
Loading = Literal["always", "metadata", "on demand"]
CHARS_PER_TOKEN = 4
# Agent Skills specification: keep SKILL.md under 5,000 tokens and 500 lines.
SKILL_MAX_TOKENS = 5_000
SKILL_MAX_LINES = 500
# An always loaded file above this is worth moving to fileMatch, manual or auto.
ALWAYS_FILE_MAX_TOKENS = 2_000


class Limits(NamedTuple):
    chars_per_token: int = CHARS_PER_TOKEN
    skill_tokens: int = SKILL_MAX_TOKENS
    skill_lines: int = SKILL_MAX_LINES
    always_file_tokens: int = ALWAYS_FILE_MAX_TOKENS


DEFAULT_LIMITS = Limits()


class Entry(NamedTuple):
    path: str
    kind: Kind
    loading: Loading
    tokens: int  # the whole file
    always_tokens: int  # the part loaded on every request
    lines: int
    flags: tuple[str, ...] = ()


class Scope(NamedTuple):
    name: str  # workspace or global
    root: str
    entries: tuple[Entry, ...]

    @property
    def always_tokens(self) -> int:
        return sum(entry.always_tokens for entry in self.entries)

    @property
    def total_tokens(self) -> int:
        return sum(entry.tokens for entry in self.entries)


def estimate_tokens(text: str, chars_per_token: int = CHARS_PER_TOKEN) -> int:
    """Characters divided by ``chars_per_token``, rounded up."""
    return math.ceil(len(text) / chars_per_token)


def estimate_label(limits: Limits = DEFAULT_LIMITS) -> str:
    return f"estimate: characters / {limits.chars_per_token}"


def tokens_text(tokens: int, limits: Limits = DEFAULT_LIMITS) -> str:
    """``~1,234 tokens (estimate: characters / 4)``."""
    return f"~{tokens:,} tokens ({estimate_label(limits)})"


def _decode(raw: bytes) -> str:
    # CRLF and LF checkouts of the same file give the same estimate.
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _line_count(text: str) -> int:
    return len(text.splitlines())


def _metadata_text(meta: Mapping[str, Any]) -> str:
    """What Kiro shows the model before it decides to load the rest."""
    return f"name: {meta.get('name', '')}\ndescription: {meta.get('description', '')}\n"


def steering_entry(path: str, raw: bytes, limits: Limits = DEFAULT_LIMITS) -> Entry:
    text = _decode(raw)
    front = parse_front_matter(text)
    inclusion = front.metadata.get("inclusion", "always")
    tokens = estimate_tokens(text, limits.chars_per_token)
    lines = _line_count(text)
    if inclusion == "always":
        flags: tuple[str, ...] = ()
        if tokens > limits.always_file_tokens:
            flags = (
                (
                    f"loaded on every request and over {limits.always_file_tokens:,} tokens; "
                    "consider fileMatch"
                ),
            )
        return Entry(path, "steering", "always", tokens, tokens, lines, flags)
    if inclusion == "auto":
        metadata = estimate_tokens(_metadata_text(front.metadata), limits.chars_per_token)
        return Entry(path, "steering", "metadata", tokens, metadata, lines)
    return Entry(path, "steering", "on demand", tokens, 0, lines)


def skill_entry(path: str, raw: bytes, limits: Limits = DEFAULT_LIMITS) -> Entry:
    text = _decode(raw)
    front = parse_front_matter(text)
    tokens = estimate_tokens(text, limits.chars_per_token)
    body_tokens = estimate_tokens(front.body, limits.chars_per_token)
    body_lines = _line_count(front.body)
    flags: list[str] = []
    if body_tokens > limits.skill_tokens or body_lines > limits.skill_lines:
        flags.append(
            f"body is ~{body_tokens:,} tokens and {body_lines:,} lines; the Agent Skills "
            f"specification recommends under {limits.skill_tokens:,} tokens and "
            f"{limits.skill_lines} lines, so move detail into references/"
        )
    metadata = estimate_tokens(_metadata_text(front.metadata), limits.chars_per_token)
    return Entry(path, "skill", "metadata", tokens, metadata, _line_count(text), tuple(flags))


def agents_md_entry(path: str, raw: bytes, limits: Limits = DEFAULT_LIMITS) -> Entry:
    text = _decode(raw)
    tokens = estimate_tokens(text, limits.chars_per_token)
    flags: tuple[str, ...] = ()
    if tokens > limits.always_file_tokens:
        flags = (
            (
                f"loaded on every request and over {limits.always_file_tokens:,} tokens; "
                "move detail to fileMatch steering"
            ),
        )
    return Entry(path, "agents-md", "always", tokens, tokens, _line_count(text), flags)


def agent_entry(path: str, raw: bytes, limits: Limits = DEFAULT_LIMITS) -> Entry:
    text = _decode(raw)
    tokens = estimate_tokens(text, limits.chars_per_token)
    return Entry(path, "agent", "on demand", tokens, 0, _line_count(text))


def is_counted(kind: Kind, path: str) -> bool:
    """Only the files Kiro reads as context: steering and agent Markdown, SKILL.md, AGENTS.md."""
    posix = PurePosixPath(path)
    match kind:
        case "skill":
            return posix.name == "SKILL.md" and len(posix.parts) == 2
        case "agents-md":
            return posix.name == "AGENTS.md"
        case "agent":
            return posix.suffix.lower() == ".md" and len(posix.parts) == 1
        case _:
            return posix.suffix.lower() == ".md"


_BUILDERS = {
    "steering": steering_entry,
    "skill": skill_entry,
    "agent": agent_entry,
    "agents-md": agents_md_entry,
}


def entries(
    kind: Kind,
    snapshot: Mapping[str, bytes],
    *,
    prefix: str = "",
    limits: Limits = DEFAULT_LIMITS,
) -> list[Entry]:
    """One entry per counted file of a collection snapshot, paths prefixed with ``prefix``."""
    build = _BUILDERS[kind]
    return [
        build(f"{prefix}{path}", snapshot[path], limits)
        for path in sorted(snapshot)
        if is_counted(kind, path)
    ]


def over_budget(scopes: Iterable[Scope], max_always: int | None) -> bool:
    """True when the always loaded total of the scopes shown is above ``max_always``."""
    if max_always is None:
        return False
    return sum(scope.always_tokens for scope in scopes) > max_always


def to_json(
    scopes: Iterable[Scope], limits: Limits = DEFAULT_LIMITS, *, max_always: int | None = None
) -> dict[str, Any]:
    shown = list(scopes)
    return {
        "estimate": estimate_label(limits),
        "always_tokens": sum(scope.always_tokens for scope in shown),
        "max_always": max_always,
        "over_budget": over_budget(shown, max_always),
        "scopes": [
            {
                "scope": scope.name,
                "root": scope.root,
                "always_tokens": scope.always_tokens,
                "total_tokens": scope.total_tokens,
                "files": [
                    entry._asdict() | {"flags": list(entry.flags)} for entry in scope.entries
                ],
            }
            for scope in shown
        ],
    }
