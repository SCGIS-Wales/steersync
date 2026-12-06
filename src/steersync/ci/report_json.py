"""``summary.json``: the whole gate run as stable, sorted JSON (requirement R12).

:func:`summary_from_json` reads it back, so ``steersync ci report`` can render the note
in a later job from the artifact alone.
"""

import json
from collections.abc import Mapping
from typing import Any, cast, get_args

from steersync.ci.model import FileScore, Finding, Level, Proposal, Summary

_KINDS = ("mr", "main", "housekeeping")
_LEVELS: tuple[str, ...] = get_args(Level)
_GRADES = ("A", "B", "C", "D", "F")
_SCOPES = ("project", "global")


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


def _fail(what: str) -> ValueError:
    return ValueError(f"invalid summary.json: {what}")


def _str(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise _fail(f"{key} must be a string")
    return value


def _opt_str(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise _fail(f"{key} must be a string or null")
    return value


def _int(data: Mapping[str, Any], key: str, default: int | None = None) -> int:
    value = data.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise _fail(f"{key} must be an integer")
    return value


def _choice(data: Mapping[str, Any], key: str, choices: tuple[str, ...]) -> str:
    value = data.get(key)
    if value not in choices:
        raise _fail(f"{key} must be one of {', '.join(choices)}")
    return cast(str, value)


def _objects(data: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, Mapping) for v in value):
        raise _fail(f"{key} must be a list of objects")
    return value


def _strings(data: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _fail(f"{key} must be a list of strings")
    return tuple(value)


def _finding(data: Mapping[str, Any]) -> Finding:
    line = data.get("line")
    if line is not None and (not isinstance(line, int) or isinstance(line, bool)):
        raise _fail("line must be an integer or null")
    return Finding(
        check=_str(data, "check"),
        path=_opt_str(data, "path"),
        level=cast(Level, _choice(data, "level", _LEVELS)),
        message=_str(data, "message"),
        exit_code=_int(data, "exit_code", 0),
        line=line,
        secret=bool(data.get("secret", False)),
    )


def _score(data: Mapping[str, Any]) -> FileScore:
    signals = data.get("signals", {})
    if not isinstance(signals, Mapping) or not all(
        isinstance(k, str) and isinstance(v, int) for k, v in signals.items()
    ):
        raise _fail("signals must map names to integers")
    return FileScore(
        path=_str(data, "path"),
        score=_int(data, "score"),
        grade=cast(Any, _choice(data, "grade", _GRADES)),
        signals=dict(signals),
    )


def _proposal(data: object) -> Proposal | None:
    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise _fail("proposal must be an object or null")
    return Proposal(
        branch=_str(data, "branch"),
        scope=cast(Any, _choice(data, "scope", _SCOPES)),
        project=_opt_str(data, "project"),
        user=_str(data, "user"),
        content_hash=_opt_str(data, "content_hash"),
    )


def summary_from_json(text: str) -> Summary:
    """The :class:`Summary` that :func:`render_summary_json` wrote; ValueError when invalid."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _fail(f"not JSON ({exc.msg})") from exc
    if not isinstance(data, Mapping):
        raise _fail("the top level must be an object")
    return Summary(
        kind=cast(Any, _choice(data, "kind", _KINDS)),
        exit_code=_int(data, "exit_code"),
        findings=tuple(_finding(f) for f in _objects(data, "findings")),
        checks_run=_strings(data, "checks_run"),
        scores=tuple(_score(s) for s in _objects(data, "scores")),
        proposal=_proposal(data.get("proposal")),
        changed=_strings(data, "changed"),
    )
