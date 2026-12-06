"""The catalogue of the default branch (R13): ``INDEX.json``, ``INDEX.md`` and scores.

Built from one default branch run (:func:`steersync.ci.pipeline.scan_main`), so the scores
match what ``steersync ci main`` reports, plus one ``git log`` pass for the last commit of
every file. Pure rendering after that: entries are sorted by path and JSON keys are sorted,
so the same commit always gives the same bytes.
"""

import json
import os
from collections.abc import Container, Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from steersync.ci import gitio
from steersync.ci.layout import classify_path
from steersync.ci.model import FileScore
from steersync.ci.pipeline import MainContext, MainScan, scan_main
from steersync.config import Config
from steersync.gitops import git_environment, run_git
from steersync.steering import parse_front_matter

INDEX_VERSION = 1
DESCRIPTION_CHARS = 200
_COMMIT_MARK = "\x01"  # git C-quotes a path holding a control character, so never a path


class CatalogueEntry(NamedTuple):
    """One file of an enabled collection on the default branch."""

    path: str
    scope: str  # "global" or "project"
    project: str | None
    collection: str
    kind: str  # the collection's lint profile: steering, skill, agent, ...
    title: str
    description: str
    inclusion: str | None  # steering only; Kiro's default is "always"
    size: int
    score: int | None  # Markdown files only
    grade: str | None
    last_commit: str | None
    last_commit_date: str | None  # committer date, ISO 8601


class Catalogue(NamedTuple):
    commit: str
    entries: tuple[CatalogueEntry, ...]
    scan: MainScan


def _shorten(text: str, limit: int = DESCRIPTION_CHARS) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _first_h1(body: str) -> str:
    in_fence = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence and stripped.startswith("# "):
            return stripped[2:].strip().rstrip("#").strip()
    return ""


def _first_paragraph(body: str) -> str:
    paragraph: list[str] = []
    in_fence = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            if paragraph:
                break
            continue
        if in_fence:
            continue
        if not stripped or stripped.startswith(("#", "<!--")):
            if paragraph:
                break
            continue
        paragraph.append(stripped)
    return " ".join(paragraph)


def describe(path: str, data: bytes | None) -> tuple[str, str, Mapping[str, Any]]:
    """``(title, description, metadata)`` of one file; empty for binary content.

    Markdown: the first H1 (else the front matter ``name``), and the front matter
    ``description`` (else the first paragraph). JSON: its ``name`` and ``description``.
    """
    if data is None:
        return "", "", {}
    text = data.decode("utf-8", errors="replace")
    if PurePosixPath(path).suffix.lower() == ".json":
        try:
            parsed = json.loads(text)
        except ValueError:
            return "", "", {}
        if not isinstance(parsed, dict):
            return "", "", {}
        name, description = parsed.get("name"), parsed.get("description")
        return (
            _shorten(name) if isinstance(name, str) else "",
            _shorten(description) if isinstance(description, str) else "",
            {},
        )
    front = parse_front_matter(text)
    metadata = front.metadata
    name = metadata.get("name")
    title = _first_h1(front.body) or (name.strip() if isinstance(name, str) else "")
    description = metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        description = _first_paragraph(front.body)
    return _shorten(title), _shorten(description), metadata


def last_commits(
    config: Config,
    repo: Path,
    ref: str,
    paths: Container[str],
    env: Mapping[str, str] | None = None,
) -> dict[str, tuple[str, str]]:
    """``path -> (commit id, committer date)`` of the newest commit touching each path.

    One ``git log`` over the history of ``ref`` (no renames); paths are read
    C-quoted, as everywhere in the gate.
    """
    git_env = git_environment(
        os.environ if env is None else env, extra_config=[("core.quotePath", "true")]
    )
    output = run_git(
        config,
        [
            "log",
            "--no-renames",
            "--no-ext-diff",
            "--name-only",
            f"--format={_COMMIT_MARK}%H %cI",
            gitio.resolve(config, repo, ref, env),
            "--",
        ],
        cwd=repo,
        env=git_env,
    ).stdout
    found: dict[str, tuple[str, str]] = {}
    current: tuple[str, str] | None = None
    for line in output.splitlines():
        if line.startswith(_COMMIT_MARK):
            sha, _, when = line[1:].partition(" ")
            current = (sha, when)
        elif line and current is not None:
            path = gitio.unquote_path(line)
            if path in paths and path not in found:
                found[path] = current
    return found


def _inclusion(kind: str, metadata: Mapping[str, Any]) -> str | None:
    if kind != "steering":
        return None
    value = metadata.get("inclusion")
    return value if isinstance(value, str) and value else "always"


def build_catalogue(ctx: MainContext) -> Catalogue:
    """Every collection file of ``ctx.ref`` with its metadata, score and last commit."""
    scan = scan_main(ctx)
    config, files = ctx.config, scan.files
    scores: dict[str, FileScore] = {s.path: s for s in scan.result.summary.scores}
    history = last_commits(config, ctx.repo, scan.commit, files.collection, ctx.env)
    entries: list[CatalogueEntry] = []
    for path in sorted(files.collection):
        verdict = classify_path(path, config)
        collection = verdict.collection or ""
        kind = config.collections[collection].lint
        data = files.contents[files.collection[path]]
        title, description, metadata = describe(path, files.texts.get(path))
        score = scores.get(path)
        sha, when = history.get(path, (None, None))
        entries.append(
            CatalogueEntry(
                path=path,
                scope=verdict.scope or "",
                project=verdict.project,
                collection=collection,
                kind=kind,
                title=title,
                description=description,
                inclusion=_inclusion(kind, metadata),
                size=len(data),
                score=score.score if score else None,
                grade=score.grade if score else None,
                last_commit=sha,
                last_commit_date=when,
            )
        )
    return Catalogue(scan.commit, tuple(entries), scan)


def render_index_json(catalogue: Catalogue) -> str:
    document = {
        "version": INDEX_VERSION,
        "commit": catalogue.commit,
        "files": [entry._asdict() for entry in catalogue.entries],
    }
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _cell(value: object) -> str:
    if value is None or value == "":
        return ""
    return " ".join(str(value).split()).replace("\\", "\\\\").replace("|", "\\|")


def _link(path: str) -> str:
    label = path.replace("[", "\\[").replace("]", "\\]")
    target = path.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
    return f"[{_cell(label)}]({target})"


def _groups(
    entries: Iterable[CatalogueEntry],
) -> list[tuple[str, str | None, str, list[CatalogueEntry]]]:
    grouped: dict[tuple[str, str, str], list[CatalogueEntry]] = {}
    for entry in entries:
        key = (entry.scope, entry.project or "", entry.collection)
        grouped.setdefault(key, []).append(entry)
    order = {"global": 0, "project": 1}
    keys = sorted(grouped, key=lambda k: (order.get(k[0], 2), k[1], k[2]))
    return [(s, p or None, c, grouped[s, p, c]) for s, p, c in keys]


def _table(entries: Sequence[CatalogueEntry]) -> list[str]:
    lines = [
        "| File | Title | Description | Inclusion | Size | Grade | Last change |",
        "| --- | --- | --- | --- | ---: | --- | --- |",
    ]
    for e in entries:
        grade = f"{e.grade} ({e.score})" if e.grade is not None else ""
        change = f"{(e.last_commit_date or '')[:10]} {(e.last_commit or '')[:12]}".strip()
        lines.append(
            f"| {_link(e.path)} | {_cell(e.title)} | {_cell(e.description)} | "
            f"{_cell(e.inclusion)} | {e.size} | {grade} | {_cell(change)} |"
        )
    return lines


def render_index_markdown(catalogue: Catalogue) -> str:
    """Grouped by scope, then project, then collection: one table per group."""
    lines = [
        "# Kiro catalogue",
        "",
        f"{len(catalogue.entries)} file(s) at commit `{catalogue.commit[:12]}`.",
        "",
    ]
    heading: tuple[str, str | None] | None = None
    for scope, project, collection, entries in _groups(catalogue.entries):
        if heading != (scope, project):
            heading = (scope, project)
            lines += ["## Global" if scope == "global" else f"## Project {project}", ""]
        lines += [f"### {collection}", "", *_table(entries), ""]
    if not catalogue.entries:
        lines += ["No Kiro content yet.", ""]
    return "\n".join(lines)
