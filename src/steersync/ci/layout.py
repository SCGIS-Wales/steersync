"""Scope and layout checks of the central repository (requirements R1 and R2).

Central paths are POSIX paths relative to the root of the central repository:
``<global_dir>/<central_dir>/...`` or ``<projects_dir>/<slug>/<central_dir>/...`` (see
docs/central-layout.md). Deny by default: a path is Kiro content only when an enabled
collection would sync it, using the same matching as the sync code (``steering.FileSpec``).
Pure functions; content never comes in here, only paths.
"""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Literal, NamedTuple

from steersync.ci.model import EXIT_SCOPE, Change, Finding, Proposal
from steersync.config import CollectionConfig, Config
from steersync.steering import FileSpec

# Files the central repository itself keeps at its root, next to global/ and projects/.
ROOT_FILES: frozenset[str] = frozenset(
    {
        "steersync-ci.yaml",
        "steersync.central.yaml",
        "README.md",
        "CODEOWNERS",
        ".gitlab-ci.yml",
        ".gitattributes",
        ".gitignore",
    }
)

Scope = Literal["root", "global", "project"]


class PathVerdict(NamedTuple):
    """Where a central path belongs and whether the gate accepts it."""

    path: str
    allowed: bool
    scope: Scope | None  # None when the path is outside global/ and projects/
    project: str | None  # the project slug for a project path
    collection: str | None  # the collection that takes the file, or the nearest one
    reason: str  # why it is refused; empty when allowed


class _Candidate(NamedTuple):
    scope: Scope
    project: str | None
    collection: str
    rest: tuple[str, ...]  # the path inside the collection directory


def _central_parts(collection: str, settings: CollectionConfig) -> tuple[str, ...]:
    return PurePosixPath(settings.central_dir or collection).parts


def _spec(settings: CollectionConfig) -> FileSpec:
    return FileSpec(settings.include, settings.exclude, settings.max_depth)


def _candidates(
    parts: tuple[str, ...], config: Config, collections: Mapping[str, CollectionConfig]
) -> list[_Candidate]:
    """Every reading of ``parts`` as a collection file, global first, shortest slug first."""
    found: list[_Candidate] = []
    global_parts = PurePosixPath(config.remote.global_dir).parts
    projects_parts = PurePosixPath(config.remote.projects_dir).parts
    for name, settings in collections.items():
        central = _central_parts(name, settings)
        if parts[: len(global_parts)] == global_parts:
            start = len(global_parts)
            if parts[start : start + len(central)] == central:
                found.append(_Candidate("global", None, name, parts[start + len(central) :]))
    if parts[: len(projects_parts)] == projects_parts:
        base = len(projects_parts)
        for end in range(base + 1, len(parts)):
            for name, settings in collections.items():
                central = _central_parts(name, settings)
                if parts[end : end + len(central)] == central:
                    slug = "/".join(parts[base:end])
                    found.append(_Candidate("project", slug, name, parts[end + len(central) :]))
    return found


def _refusal(candidate: _Candidate, settings: CollectionConfig) -> str:
    """Why the collection does not take the file, or an empty string when it does."""
    rest = candidate.rest
    if not rest:
        return "is a collection directory, not a file"
    if candidate.scope == "global" and settings.global_path is None:
        return "has no global scope, so nothing under the global directory is synced"
    if candidate.scope == "project" and settings.workspace_path is None:
        return "has no project scope, so nothing under a project directory is synced"
    spec = _spec(settings)
    if spec.max_depth is not None and len(rest) > spec.max_depth:
        return f"only syncs {spec.max_depth} directory level(s) deep"
    if any(part.startswith(".") for part in rest[:-1]):
        return "never syncs hidden directories"
    if rest[-1].startswith(".") and rest[-1] not in spec.literal_names():
        return "only syncs a hidden file its include patterns name exactly"
    if not spec.matcher()("/".join(rest)):
        return "does not include this file (include and exclude patterns)"
    return ""


def _verdict(path: str, candidate: _Candidate, allowed: bool, reason: str = "") -> PathVerdict:
    return PathVerdict(
        path, allowed, candidate.scope, candidate.project, candidate.collection, reason
    )


def _outside_scope(parts: tuple[str, ...], config: Config) -> bool:
    return parts[0] not in {
        PurePosixPath(config.remote.global_dir).parts[0],
        PurePosixPath(config.remote.projects_dir).parts[0],
    }


def classify_path(path: str, config: Config) -> PathVerdict:
    """Classify one central path against the enabled collections of ``config``."""
    pure = PurePosixPath(path)
    parts = pure.parts
    if not parts or pure.is_absolute() or any(p in {"..", "."} for p in parts) or "\0" in path:
        return PathVerdict(path, False, None, None, None, "is not a safe relative path")
    if len(parts) == 1 and parts[0] in ROOT_FILES:
        return PathVerdict(path, True, "root", None, None, "")
    if _outside_scope(parts, config):
        where = f"{config.remote.global_dir}/ or {config.remote.projects_dir}/<project>/"
        return PathVerdict(path, False, None, None, None, f"is outside {where}")
    enabled = config.enabled_collections()
    candidates = _candidates(parts, config, enabled)
    first_refusal: tuple[_Candidate, str] | None = None
    for candidate in candidates:
        reason = _refusal(candidate, enabled[candidate.collection])
        if not reason:
            return _verdict(path, candidate, True)
        if first_refusal is None:
            first_refusal = (candidate, f"collection {candidate.collection!r} {reason}")
    if first_refusal is not None:
        return _verdict(path, first_refusal[0], False, first_refusal[1])
    disabled = {n: c for n, c in config.collections.items() if n not in enabled}
    off = next(iter(_candidates(parts, config, disabled)), None)
    if off is not None:
        return _verdict(path, off, False, f"collection {off.collection!r} is disabled")
    scope: Scope = "global" if parts[0] == config.remote.global_dir else "project"
    return PathVerdict(path, False, scope, None, None, "is not in any collection directory")


def check_layout(paths: Iterable[str], config: Config) -> list[Finding]:
    """R2: every path that is not Kiro content of an enabled collection (deny by default)."""
    findings: list[Finding] = []
    for path in paths:
        verdict = classify_path(path, config)
        if verdict.allowed:
            continue
        findings.append(
            Finding(
                "layout",
                path,
                "error",
                f"not Kiro content: {path} {verdict.reason}",
                EXIT_SCOPE,
            )
        )
    return findings


def _proposal_prefix(proposal: Proposal, config: Config) -> str:
    if proposal.scope == "global" or proposal.project is None:
        return f"{config.remote.global_dir}/"
    return f"{config.remote.projects_dir}/{proposal.project}/"


def _in_scope(path: str, proposal: Proposal, config: Config) -> bool:
    if not path.startswith(_proposal_prefix(proposal, config)):
        return False
    if proposal.scope == "global":
        return True
    # A nested project (group/app/sub) shares the prefix of group/app: when the path reads
    # as a collection file, its slug must be the proposal's own.
    verdict = classify_path(path, config)
    return verdict.project is None or verdict.project == proposal.project


def check_scope(
    changes: Sequence[Change], proposal: Proposal | None, config: Config
) -> list[Finding]:
    """R1: every changed path of a proposal stays in that proposal's own folder."""
    if proposal is None:
        return []
    prefix = _proposal_prefix(proposal, config)
    owner = "the global proposal" if proposal.scope == "global" else f"project {proposal.project}"
    return [
        Finding(
            "scope",
            change.path,
            "error",
            f"{change.path} is outside {prefix}, the folder of {owner}",
            EXIT_SCOPE,
        )
        for change in changes
        if not _in_scope(change.path, proposal, config)
    ]
