"""Read only views of the central repository cache and of local provenance.

Helpers behind ``steersync search``, ``show`` and ``why``. Central paths are relative to the
root of the central repository: ``global/<collection dir>/...`` or
``projects/<slug>/<collection dir>/...`` (see docs/central-layout.md).
"""

import os
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NamedTuple

from steersync import gitops
from steersync.config import CollectionConfig, Config
from steersync.errors import GitError
from steersync.steering import FileSpec, discover_files, file_digest, lock_collections

MAX_LINE_CHARS = 200
State = Literal["unchanged", "edited", "not-pulled", "local-only"]
STATE_TEXT: dict[str, str] = {
    "unchanged": "unchanged since the last pull",
    "edited": "edited locally since the last pull",
    "not-pulled": "in the central repository but not pulled yet",
    "local-only": "local only (not in the central repository)",
}


class Location(NamedTuple):
    """Where one file lives in the central repository."""

    central_path: str  # relative to the central repository root, posix
    collection: str
    project: str | None  # None for global

    @property
    def scope(self) -> str:
        return self.project or "global"


class Match(NamedTuple):
    location: Location
    line: int
    text: str


class Commit(NamedTuple):
    sha: str
    date: str
    subject: str
    full_sha: str = ""


class Provenance(NamedTuple):
    """Where a local file comes from, and how it compares with the last pull."""

    local_path: Path
    collection: str
    project: str | None
    central_path: str
    commit: str | None
    synced_at: str | None
    state: State

    @property
    def scope(self) -> str:
        return self.project or "global"

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.local_path),
            "collection": self.collection,
            "scope": self.scope,
            "central_path": self.central_path,
            "commit": self.commit,
            "synced_at": self.synced_at,
            "state": self.state,
        }


def _spec(collection: CollectionConfig) -> FileSpec:
    return FileSpec(collection.include, collection.exclude, collection.max_depth)


def _central_dirs(collections: Mapping[str, CollectionConfig]) -> dict[str, str]:
    return {c.central_dir or name: name for name, c in collections.items()}


def project_slugs(
    cache_dir: Path, config: Config, collections: Mapping[str, CollectionConfig]
) -> list[str]:
    """Every project slug under ``projects/`` that holds at least one collection directory."""
    base = cache_dir / config.remote.projects_dir
    names = _central_dirs(collections)
    slugs: list[str] = []
    for current, dirs, _ in os.walk(base, followlinks=False):
        here = Path(current)
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        if here != base and any(d in names for d in dirs):
            slugs.append(here.relative_to(base).as_posix())
        dirs[:] = [d for d in dirs if here == base or d not in names]
    return slugs


def central_files(
    cache_dir: Path,
    config: Config,
    collections: Mapping[str, CollectionConfig],
    *,
    scope: str | None = None,
) -> list[tuple[Location, Path]]:
    """Every central file of ``collections``; ``scope`` is ``global``, a slug or None (all)."""
    bases: list[tuple[str | None, str]] = []
    if scope in {None, "global"}:
        bases.append((None, config.remote.global_dir))
    if scope != "global":
        slugs = project_slugs(cache_dir, config, collections)
        bases.extend(
            (slug, f"{config.remote.projects_dir}/{slug}")
            for slug in slugs
            if scope is None or slug == scope
        )
    found: list[tuple[Location, Path]] = []
    for project, prefix in bases:
        for name, collection in collections.items():
            directory = cache_dir / prefix / (collection.central_dir or name)
            if project is None and collection.global_path is None:
                continue
            if project is not None and collection.workspace_path is None:
                continue
            for path in discover_files(directory, _spec(collection), follow_symlinks=False):
                relative = path.relative_to(cache_dir).as_posix()
                found.append((Location(relative, name, project), path))
    return found


def search(files: list[tuple[Location, Path]], text: str) -> list[Match]:
    """Lines that contain ``text``, ignoring case; binary files are skipped."""
    needle = text.casefold()
    matches: list[Match] = []
    for location, path in files:
        try:
            content = path.read_text("utf-8")
        except OSError, UnicodeDecodeError:
            continue
        for number, line in enumerate(content.splitlines(), start=1):
            if needle in line.casefold():
                shown = line.strip()
                if len(shown) > MAX_LINE_CHARS:
                    shown = shown[: MAX_LINE_CHARS - 3] + "..."
                matches.append(Match(location, number, shown))
    return matches


def locate(
    central_path: str, config: Config, collections: Mapping[str, CollectionConfig]
) -> Location | None:
    """Which collection and scope a central path belongs to, or None."""
    parts = PurePosixPath(central_path.strip("/")).parts
    names = _central_dirs(collections)
    if len(parts) >= 3 and parts[0] == config.remote.global_dir and parts[1] in names:
        name = names[parts[1]]
        if _selected(collections[name], parts[2:]):
            return Location("/".join(parts), name, None)
    if len(parts) >= 4 and parts[0] == config.remote.projects_dir:
        for index in range(2, len(parts) - 1):
            found = names.get(parts[index])
            if found is not None and _selected(collections[found], parts[index + 1 :]):
                return Location("/".join(parts), found, "/".join(parts[1:index]))
    return None


def _selected(collection: CollectionConfig, rest: tuple[str, ...]) -> bool:
    return _spec(collection).matcher()("/".join(rest))


def receivers(location: Location, collection: CollectionConfig) -> str:
    """Who gets this file on the next pull."""
    if location.project is not None:
        return f"the project {location.project}"
    if collection.global_path is not None:
        return f"every machine (~/.kiro/{collection.global_path}), so every project"
    return "every project"


def last_commit(
    config: Config, cache_dir: Path, central_path: str, env: Mapping[str, str]
) -> Commit | None:
    """The last commit of the cache clone that changed ``central_path``."""
    try:
        result = gitops.run_git(
            config,
            ["log", "-1", "--format=%h%x00%cs%x00%s%x00%H", "--", central_path],
            cwd=cache_dir,
            env=env,
        )
    except GitError:
        return None
    fields = result.stdout.strip().split("\0")
    if len(fields) != 4:
        return None
    return Commit(*fields)


def history_cut_at(cache_dir: Path, commit: Commit) -> bool:
    """True when ``commit`` is where a shallow clone's history stops.

    The cache clone is shallow, so for a file unchanged since that commit git can only
    name the boundary; the real change may be older.
    """
    marker = cache_dir / ".git" / "shallow"
    try:
        boundaries = set(marker.read_text("utf-8").split())
    except OSError:
        return False
    return commit.full_sha in boundaries


class Target(NamedTuple):
    collection: str
    directory: Path
    relative: str


def match_local(
    path: Path, collections: Mapping[str, CollectionConfig], targets: Mapping[str, Path | None]
) -> Target | None:
    """The collection whose local directory holds ``path`` (the deepest one wins)."""
    best: Target | None = None
    resolved = path.resolve()
    for name, directory in targets.items():
        if directory is None:
            continue
        base = directory.resolve()
        if not resolved.is_relative_to(base):
            continue
        relative = resolved.relative_to(base).as_posix()
        if not _spec(collections[name]).matcher()(relative):
            continue
        if best is None or len(base.parts) > len(best.directory.parts):
            best = Target(name, base, relative)
    return best


def provenance(
    path: Path,
    target: Target,
    *,
    project: str | None,
    central_path: str,
    lock: Mapping[str, Any],
    central_file: Path | None,
) -> Provenance:
    """Compare a local file with its last sync record."""
    recorded = lock_collections(lock).get(target.collection, {})
    digest = recorded.get(target.relative)
    state: State
    if digest is not None:
        state = "unchanged" if file_digest(path.read_bytes()) == digest else "edited"
    elif central_file is not None and central_file.is_file():
        state = "not-pulled"
    else:
        state = "local-only"
    commit = lock.get("commit") if digest is not None else None
    synced = lock.get("synced_at") if digest is not None else None
    return Provenance(
        path,
        target.collection,
        project,
        central_path,
        commit if isinstance(commit, str) else None,
        synced if isinstance(synced, str) else None,
        state,
    )


def central_path_for(
    config: Config, collection: CollectionConfig, name: str, project: str | None, relative: str
) -> str:
    base = (
        config.remote.global_dir if project is None else f"{config.remote.projects_dir}/{project}"
    )
    return f"{base}/{collection.central_dir or name}/{relative}"
