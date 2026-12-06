"""Convert other agents' rules into Kiro steering, and Kiro content into other formats.

Import reads the rule files of Claude Code (``CLAUDE.md``), Cursor (``.cursor/rules/*.mdc``
and the legacy ``.cursorrules``), GitHub Copilot (``.github/copilot-instructions.md`` and
``.github/instructions/*.instructions.md``) and ``AGENTS.md``, and turns each into one
steering file with the matching inclusion mode.

Export writes a Kiro power or one ``AGENTS.md``. The power layout follows the Kiro powers
documentation: ``plugin.json`` (name, version, description), ``skills/<name>/...``,
``mcp.json`` and ``dev.kiro/steering/*.md``. It is kept minimal on purpose.

Everything here is pure: it reads files and returns plans; the command writes them.
"""

import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NamedTuple

from steersync import kiro_rules
from steersync.steering import FileSpec, discover_files, parse_front_matter

Source = Literal["claude", "cursor", "copilot", "agents-md"]
SOURCES: tuple[Source, ...] = ("claude", "cursor", "copilot", "agents-md")
POWER_VERSION = "0.1.0"
AGENTS_MD_NOTE = (
    "steersync already syncs AGENTS.md files as the agents-md collection and Kiro reads "
    "them directly; they are converted to steering only with --from agents-md"
)
_KEBAB_STRIP_RE = re.compile(r"[^a-z0-9]+")
_H1_RE = re.compile(r"^#\s+\S", re.MULTILINE)
_HEADING_RE = re.compile(r"^(#{1,5})(\s)")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_SKIP_DIRS = frozenset({"node_modules", ".venv", "venv", "dist", "build", "target", ".git"})


class InteropError(Exception):
    """A conversion that cannot be done safely (an unknown format, a literal secret)."""


class Found(NamedTuple):
    """One rule file of another agent, relative to the workspace root."""

    source: Source
    relative: str


class Conversion(NamedTuple):
    """One steering file to write under ``.kiro/steering/``."""

    source: Source
    origin: str  # path of the original file, relative to the workspace root
    target: str  # file name under the steering directory
    inclusion: str
    content: str


def kebab(text: str) -> str:
    """Lowercase kebab case, the form Kiro uses for steering file names."""
    return _KEBAB_STRIP_RE.sub("-", text.lower()).strip("-")


def _title(name: str) -> str:
    return " ".join(word.capitalize() for word in name.split("-")) or "Rules"


# --- finding the rule files -------------------------------------------------------------


def source_of(relative: str) -> Source | None:
    """Which agent a file belongs to, from its path alone."""
    path = PurePosixPath(relative)
    if path.name == "CLAUDE.md":
        return "claude"
    if path.suffix == ".mdc" or path.name == ".cursorrules":
        return "cursor"
    if path.name == "copilot-instructions.md" or path.name.endswith(".instructions.md"):
        return "copilot"
    if path.name == "AGENTS.md":
        return "agents-md"
    return None


def _existing(root: Path, candidates: Iterable[str]) -> list[str]:
    return [c for c in candidates if (root / c).is_file()]


def _under(root: Path, directory: str, pattern: str) -> list[str]:
    base = root / directory
    files = discover_files(base, FileSpec(include=(pattern,)), follow_symlinks=False)
    return [f"{directory}/{f.relative_to(base).as_posix()}" for f in files]


def find_sources(root: Path, sources: Sequence[Source] = SOURCES) -> list[Found]:
    """Every rule file of the requested agents in the usual places of a workspace."""
    found: list[Found] = []
    for source in sources:
        if source == "claude":
            relatives = _existing(root, ("CLAUDE.md", ".claude/CLAUDE.md"))
        elif source == "cursor":
            relatives = [*_under(root, ".cursor/rules", "**/*.mdc")]
            relatives += _existing(root, (".cursorrules",))
        elif source == "copilot":
            relatives = _existing(root, (".github/copilot-instructions.md",))
            relatives += _under(root, ".github/instructions", "**/*.instructions.md")
        else:
            relatives = _existing(root, ("AGENTS.md",))
        found.extend(Found(source, r) for r in relatives)
    return found


# --- converting one file ----------------------------------------------------------------


def _globs(value: object) -> list[str]:
    """Cursor ``globs`` and Copilot ``applyTo``: a comma separated string or a list."""
    items: list[str] = []
    raw = value if isinstance(value, list) else [value]
    for item in raw:
        if isinstance(item, str):
            items.extend(p.strip() for p in item.split(",") if p.strip())
    return items


def _yaml_string(value: str) -> str:
    """A double quoted YAML scalar (JSON strings are valid YAML)."""
    return json.dumps(" ".join(value.split()), ensure_ascii=False)


def front_matter(
    *, always: bool, globs: Sequence[str], description: str | None, name: str
) -> tuple[str, str]:
    """The Kiro inclusion for a rule and its front matter block.

    ``always`` wins; then file patterns give ``fileMatch`` (a list when there are several,
    because a comma separated string never matches); a description alone gives ``auto``
    with a name; a rule with none of these is ``manual``.
    """
    if always or list(globs) == ["**"] or list(globs) == ["**/*"]:
        return "always", "---\ninclusion: always\n---\n"
    if globs:
        if len(globs) == 1:
            pattern = _yaml_string(globs[0])
        else:
            pattern = "[" + ", ".join(_yaml_string(g) for g in globs) + "]"
        return "fileMatch", f"---\ninclusion: fileMatch\nfileMatchPattern: {pattern}\n---\n"
    if description and description.strip():
        return "auto", (
            f"---\ninclusion: auto\nname: {name}\ndescription: {_yaml_string(description)}\n---\n"
        )
    return "manual", "---\ninclusion: manual\n---\n"


def _outside_fences(body: str) -> Iterator[str]:
    fenced = False
    for line in body.splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
        elif not fenced:
            yield line


def has_h1(body: str) -> bool:
    """A level one heading outside fenced code blocks."""
    return any(_H1_RE.match(line) for line in _outside_fences(body))


def _body(text: str, name: str) -> str:
    body = text.lstrip("﻿").lstrip("\r\n").replace("\r\n", "\n").rstrip() + "\n"
    if not has_h1(body):
        body = f"# {_title(name)}\n\n{body}"
    return body


def _scoped_dir(relative: str, file_name: str, *, ignore: Sequence[str] = ()) -> str | None:
    """The directory a nested CLAUDE.md or AGENTS.md applies to, or None at the root."""
    parent = PurePosixPath(relative).parent.as_posix()
    if parent in {".", *ignore} or PurePosixPath(relative).name != file_name:
        return None
    return parent


def convert(source: Source, relative: str, text: str) -> Conversion:
    """Turn one rule file into a steering file (the target name is not yet unique)."""
    parsed = parse_front_matter(text.lstrip("﻿"))
    meta: Mapping[str, Any] = parsed.metadata if parsed.present and not parsed.error else {}
    body_text = parsed.body if parsed.present and not parsed.error else text
    path = PurePosixPath(relative)
    always = False
    globs: list[str] = []
    description: str | None = None
    if source == "claude":
        scope = _scoped_dir(relative, "CLAUDE.md", ignore=(".claude",))
        name = kebab(f"claude-{scope}") if scope else "claude"
        always, globs = scope is None, [f"{scope}/**"] if scope else []
    elif source == "agents-md":
        scope = _scoped_dir(relative, "AGENTS.md")
        name = kebab(f"agents-{scope}") if scope else "agents"
        always, globs = scope is None, [f"{scope}/**"] if scope else []
    elif source == "cursor":
        if path.name == ".cursorrules":
            name, always = "cursorrules", True
        else:
            parts = path.parts
            inner = parts[2:] if parts[:2] == (".cursor", "rules") else parts[-1:]
            name = kebab("-".join(PurePosixPath(*inner).with_suffix("").parts)) or "cursor-rule"
            always = meta.get("alwaysApply") is True or not parsed.present
            globs = _globs(meta.get("globs"))
            value = meta.get("description")
            description = value if isinstance(value, str) else None
    elif path.name == "copilot-instructions.md":
        name, always = "copilot-instructions", True
    else:
        name = kebab(path.name.removesuffix(".instructions.md")) or "copilot-rule"
        globs = _globs(meta.get("applyTo"))
        value = meta.get("description")
        description = value if isinstance(value, str) else None
    inclusion, header = front_matter(always=always, globs=globs, description=description, name=name)
    return Conversion(source, relative, f"{name}.md", inclusion, header + _body(body_text, name))


def unique_targets(conversions: Sequence[Conversion]) -> list[Conversion]:
    """Give each conversion its own file name (``name-2.md`` on a clash)."""
    taken: set[str] = set()
    result: list[Conversion] = []
    for item in conversions:
        stem = item.target.removesuffix(".md")
        target, count = item.target, 1
        while target in taken:
            count += 1
            target = f"{stem}-{count}.md"
        taken.add(target)
        if target != item.target:
            item = item._replace(target=target)  # noqa: PLW2901 - renamed copy
            name_line = f"name: {stem}\n"
            if name_line in item.content:
                renamed = f"name: {target.removesuffix('.md')}\n"
                item = item._replace(content=item.content.replace(name_line, renamed, 1))  # noqa: PLW2901
        result.append(item)
    return result


def plan_import(root: Path, found: Sequence[Found]) -> list[Conversion]:
    """Read and convert every found file."""
    conversions = [
        convert(f.source, f.relative, (root / f.relative).read_text("utf-8", errors="replace"))
        for f in found
    ]
    return unique_targets(conversions)


# --- export -----------------------------------------------------------------------------


def _relative_files(directory: Path, spec: FileSpec) -> dict[str, bytes]:
    return {
        f.relative_to(directory).as_posix(): f.read_bytes()
        for f in discover_files(directory, spec, follow_symlinks=False)
    }


def mcp_for_power(data: object) -> dict[str, Any]:
    """The workspace ``mcp.json`` for a power; a literal secret refuses the export.

    ``${VAR}`` placeholders stay, so each machine supplies its own value.
    """
    secrets = [i.message for i in kiro_rules.mcp_issues(data) if i.rule == "mcp-literal-secret"]
    if secrets:
        raise InteropError("mcp.json holds a literal secret: " + "; ".join(secrets))
    if not isinstance(data, dict):
        raise InteropError("mcp.json is not a JSON object")
    return data


def power_files(
    *,
    name: str,
    description: str,
    steering_dir: Path,
    skills_dir: Path | None,
    mcp_file: Path | None,
    version: str = POWER_VERSION,
) -> dict[str, bytes]:
    """Every file of a Kiro power, keyed by its path inside the power directory."""
    manifest = {"name": name, "version": version, "description": description}
    files: dict[str, bytes] = {
        "plugin.json": (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    }
    for relative, data in _relative_files(steering_dir, FileSpec(("**/*.md",))).items():
        files[f"dev.kiro/steering/{relative}"] = data
    if skills_dir is not None:
        skill_spec = FileSpec(("**/*",), ("**/__pycache__/**", "**/node_modules/**"))
        for relative, data in _relative_files(skills_dir, skill_spec).items():
            files[f"skills/{relative}"] = data
    if mcp_file is not None and mcp_file.is_file():
        try:
            data = json.loads(mcp_file.read_text("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InteropError(f"{mcp_file} is not valid JSON: {exc}") from exc
        clean = mcp_for_power(data)
        files["mcp.json"] = (json.dumps(clean, indent=2) + "\n").encode("utf-8")
    return files


def _demote(body: str) -> str:
    """Push every heading one level down, outside fenced code blocks."""
    lines: list[str] = []
    fenced = False
    for line in body.splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
        elif not fenced:
            line = _HEADING_RE.sub(r"#\1\2", line)  # noqa: PLW2901 - rewritten line
        lines.append(line)
    return "\n".join(lines).strip() + "\n"


def agents_md(steering_dir: Path, *, source_label: str = ".kiro/steering") -> tuple[str, list[str]]:
    """One ``AGENTS.md`` from the always included steering, and the files it took."""
    used: list[str] = []
    sections: list[str] = []
    for relative, raw in sorted(_relative_files(steering_dir, FileSpec(("**/*.md",))).items()):
        text = raw.decode("utf-8", errors="replace")
        parsed = parse_front_matter(text)
        if parsed.error or parsed.metadata.get("inclusion", "always") != "always":
            continue
        used.append(relative)
        body = _demote(parsed.body)
        if not has_h1(parsed.body):
            stem = PurePosixPath(relative).with_suffix("").as_posix()
            body = f"## {_title(kebab(stem))}\n\n{body}"
        sections.append(body)
    header = (
        "# AGENTS.md\n\n"
        f"Generated by steersync export from the always included steering in {source_label}. "
        "Edit those files and export again instead of editing this one.\n"
    )
    return "\n".join([header, *sections]), used
