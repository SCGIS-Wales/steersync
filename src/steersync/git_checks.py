"""Path and git edge cases reported by ``steersync doctor``.

Each check returns a :class:`GitCheck` with a status of ``ok``, ``warn`` or ``skipped``,
one line of detail and a fix hint. The pure functions take the inputs they judge (tree
paths, configuration values, the environment) so they can be tested without git; the
``*_from_git`` helpers and :func:`run` gather those inputs and never raise: a git failure
becomes a ``skipped`` check that names the reason.
"""

import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Literal, NamedTuple

from steersync import gitops, sync
from steersync.config import Config
from steersync.paths import cache_repo_dir

Status = Literal["ok", "warn", "skipped"]

WINDOWS_MAX_PATH = 260
HOOK_COMMAND = "steersync push --from-hook"
_TRUE = {"true", "yes", "on", "1"}
_FALSE = {"false", "no", "off", "0"}


class GitCheck(NamedTuple):
    check: str
    status: Status
    detail: str
    hint: str = ""

    @property
    def ok(self) -> bool:
        return self.status != "warn"

    def to_dict(self) -> dict[str, object]:
        return {
            "check": self.check,
            "status": self.status,
            "ok": self.ok,
            "detail": self.detail,
            "hint": self.hint,
        }


def skipped(check: str, reason: str) -> GitCheck:
    return GitCheck(check, "skipped", f"skipped: {reason}")


def _prefixes(paths: Iterable[str]) -> list[str]:
    """Every path and every directory above it, in first seen order."""
    seen: dict[str, None] = {}
    for path in paths:
        parts = path.split("/")
        for end in range(1, len(parts) + 1):
            seen.setdefault("/".join(parts[:end]), None)
    return list(seen)


def _collisions(paths: Iterable[str], key: Callable[[str], str]) -> list[tuple[str, str]]:
    """Pairs of distinct paths (or directories) that ``key`` maps to the same value."""
    first: dict[str, str] = {}
    pairs: list[tuple[str, str]] = []
    for path in _prefixes(paths):
        folded = key(path)
        if folded in first:
            pairs.append((first[folded], path))
        else:
            first[folded] = path
    return pairs


def case_collisions(paths: Iterable[str]) -> list[tuple[str, str]]:
    """Paths that differ only by case: one overwrites the other on macOS and Windows."""
    return _collisions(paths, str.casefold)


def unicode_collisions(paths: Iterable[str]) -> list[tuple[str, str]]:
    """Paths that are different bytes but the same NFC string (NFC and NFD spellings)."""
    return _collisions(paths, lambda p: unicodedata.normalize("NFC", p))


def _pairs_text(pairs: Sequence[tuple[str, str]]) -> str:
    a, b = pairs[0]
    more = f" (+{len(pairs) - 1} more)" if len(pairs) > 1 else ""
    return f"{a!r} and {b!r}{more}"


def case_check(paths: Sequence[str]) -> GitCheck:
    pairs = case_collisions(paths)
    if not pairs:
        return GitCheck("case collisions", "ok", f"{len(paths)} central paths, none differ by case")
    return GitCheck(
        "case collisions",
        "warn",
        f"{_pairs_text(pairs)} differ only by case; on macOS and Windows one overwrites the other",
        "rename one of them in the central repository",
    )


def _flag(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    return True if lowered in _TRUE else False if lowered in _FALSE else None


def unicode_check(
    paths: Sequence[str], *, platform: str = sys.platform, precompose: str | None = None
) -> GitCheck:
    """NFC/NFD duplicates in the tree; on macOS also ``core.precomposeunicode=false``."""
    pairs = unicode_collisions(paths)
    decomposed = [p for p in paths if unicodedata.normalize("NFC", p) != p]
    note = ""
    if platform == "darwin" and _flag(precompose) is False:
        note = "; core.precomposeunicode is false, so macOS (NFD) names are not precomposed"
    if pairs:
        return GitCheck(
            "unicode normalisation",
            "warn",
            f"{_pairs_text(pairs)} are the same name in NFC{note}",
            "keep one spelling (NFC) of the name in the central repository",
        )
    if note and decomposed:
        return GitCheck(
            "unicode normalisation",
            "warn",
            f"{len(decomposed)} central path(s) are NFD, e.g. {decomposed[0]!r}{note}",
            "git config --global core.precomposeunicode true",
        )
    return GitCheck(
        "unicode normalisation",
        "ok",
        f"no NFC/NFD duplicates ({len(decomposed)} NFD path(s)){note}",
    )


def long_path_check(
    paths: Sequence[str],
    bases: Sequence[Path],
    *,
    platform: str = sys.platform,
    longpaths: str | None = None,
) -> GitCheck:
    """Windows only: the longest central path under each base against MAX_PATH."""
    name = "windows long paths"
    if platform != "win32":
        return skipped(name, "not Windows")
    enabled = _flag(longpaths) is True
    state = "core.longpaths is true" if enabled else "core.longpaths is not set"
    if not paths or not bases:
        return GitCheck(name, "ok", f"{state}; no central paths to measure")
    longest = max(paths, key=len)
    base = max(bases, key=lambda b: len(str(b)))
    length = len(str(base)) + 1 + len(longest)
    if length > WINDOWS_MAX_PATH and not enabled:
        return GitCheck(
            name,
            "warn",
            f"{state}; {longest!r} under {base} is {length} characters (limit {WINDOWS_MAX_PATH})",
            "git config --global core.longpaths true",
        )
    return GitCheck(name, "ok", f"{state}; longest path is {length} characters")


def hooks_path_check(hooks_path: str | None) -> GitCheck:
    """``core.hooksPath`` set: git runs a hook manager's hooks, not .git/hooks."""
    if not hooks_path:
        return GitCheck("hooks path", "ok", "core.hooksPath is not set; .git/hooks is used")
    return GitCheck(
        "hooks path",
        "warn",
        f"core.hooksPath is {hooks_path}; git does not run steersync's pre-push hook in "
        ".git/hooks (steersync never changes core.hooksPath)",
        f"add `{HOOK_COMMAND}` to the pre-push hook of your hook manager "
        "(husky, lefthook, pre-commit)",
    )


def environment_check(env: Mapping[str, str]) -> GitCheck:
    """``GIT_DIR`` or ``GIT_WORK_TREE`` set, as they are inside git hooks."""
    found = [f"{key}={env[key]}" for key in ("GIT_DIR", "GIT_WORK_TREE") if env.get(key)]
    if not found:
        return GitCheck("git environment", "ok", "GIT_DIR and GIT_WORK_TREE are not set")
    return GitCheck(
        "git environment",
        "warn",
        f"{', '.join(found)} set; steersync resolves the workspace from them",
        "unset them unless you mean that repository",
    )


def _absolute(raw: str, base: Path) -> Path:
    path = Path(raw)
    return (path if path.is_absolute() else base / path).resolve()


def layout_checks(
    git_dir: str, common_dir: str, superproject: str, workspace: Path
) -> list[GitCheck]:
    """Linked worktree and submodule, from ``git rev-parse`` output in ``workspace``."""
    linked = _absolute(git_dir, workspace) != _absolute(common_dir, workspace)
    worktree = (
        GitCheck(
            "worktree",
            "ok",
            f"linked worktree; hooks are shared through {_absolute(common_dir, workspace)}",
        )
        if linked
        else GitCheck("worktree", "ok", "main working tree")
    )
    if not superproject.strip():
        return [worktree, GitCheck("submodule", "ok", "not a submodule")]
    return [
        worktree,
        GitCheck(
            "submodule",
            "warn",
            f"inside a submodule of {superproject.strip()}; the pre-push hook and the project "
            "slug come from the submodule's own origin",
            "run steersync in the superproject if its slug is the one you mean",
        ),
    ]


# --- gathering the inputs from git ------------------------------------------------------------


_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def unquote_path(line: str) -> str:
    """A path as git prints it with ``core.quotePath``: C quoting, octal UTF-8 bytes.

    Quoted output is ASCII, so it reads the same whatever encoding Python decodes git's
    output with (the locale's code page on Windows).
    """
    if len(line) < 2 or not (line.startswith('"') and line.endswith('"')):
        return line
    body, out, i = line[1:-1], bytearray(), 0
    while i < len(body):
        char = body[i]
        if char != "\\" or i + 1 == len(body):
            out += char.encode()
            i += 1
        elif body[i + 1 : i + 4].isdigit() and len(body[i + 1 : i + 4]) == 3:
            out.append(int(body[i + 1 : i + 4], 8) & 0xFF)
            i += 4
        else:
            out.append(_ESCAPES.get(body[i + 1], ord(body[i + 1]) & 0xFF))
            i += 2
    return out.decode("utf-8", errors="replace")


def tree_paths(config: Config, repo: Path, env: Mapping[str, str]) -> list[str]:
    """Every file path in ``HEAD`` of ``repo``; raises GitError when git fails."""
    quoted = gitops.git_environment(env, extra_config=[("core.quotePath", "true")])
    result = gitops.run_git(config, ["ls-tree", "-r", "--name-only", "HEAD"], cwd=repo, env=quoted)
    return [unquote_path(line) for line in result.stdout.splitlines() if line]


def _guarded(name: str, func: Callable[[], list[GitCheck]]) -> list[GitCheck]:
    try:
        return func()
    except Exception as exc:  # a check must never end doctor
        reason = (gitops.redact_url(str(exc)).splitlines() or [type(exc).__name__])[0]
        return [skipped(name, reason)]


def central_checks(
    config: Config, workspace: Path | None, env: Mapping[str, str], platform: str = sys.platform
) -> list[GitCheck]:
    """Case, Unicode and long path checks over the cache clone of the central repository."""
    names = ("case collisions", "unicode normalisation", "windows long paths")
    git_env = gitops.git_environment(env)

    def gather() -> list[GitCheck]:
        if not config.remote.url:
            return [skipped(n, "no central repository configured") for n in names]
        cache = cache_repo_dir(config, env, sync.central_url(config))
        if not (cache / ".git").is_dir():
            return [skipped(n, "no cache clone yet; run steersync pull") for n in names]
        paths = tree_paths(config, cache, git_env)
        where = workspace if workspace is not None else cache
        return [
            case_check(paths),
            unicode_check(
                paths,
                platform=platform,
                precompose=gitops.config_value(config, where, "core.precomposeunicode", git_env),
            ),
            long_path_check(
                paths,
                [cache, *([workspace] if workspace is not None else [])],
                platform=platform,
                longpaths=gitops.config_value(config, where, "core.longpaths", git_env),
            ),
        ]

    checks = _guarded("central paths", gather)
    if checks and checks[0].check == "central paths":
        return [skipped(n, checks[0].detail.removeprefix("skipped: ")) for n in names]
    return checks


def workspace_checks(
    config: Config, workspace: Path | None, env: Mapping[str, str]
) -> list[GitCheck]:
    """Worktree, submodule and hooks path checks for the workspace."""
    names = ("worktree", "submodule", "hooks path")
    if workspace is None:
        return [skipped(n, "not inside a git repository") for n in names]
    git_env = gitops.git_environment(env)

    def layout() -> list[GitCheck]:
        result = gitops.run_git(
            config,
            ["rev-parse", "--git-dir", "--git-common-dir", "--show-superproject-working-tree"],
            cwd=workspace,
            env=git_env,
        )
        lines = [*result.stdout.splitlines(), "", "", ""]
        return layout_checks(lines[0], lines[1], lines[2], workspace)

    def hooks() -> list[GitCheck]:
        value = gitops.config_value(config, workspace, "core.hooksPath", git_env)
        return [hooks_path_check(value)]

    found = _guarded("worktree", layout)
    if found[0].status == "skipped":
        found = [found[0], skipped("submodule", found[0].detail.removeprefix("skipped: "))]
    return [*found, *_guarded("hooks path", hooks)]


def run(
    config: Config, workspace: Path | None, env: Mapping[str, str], platform: str = sys.platform
) -> list[GitCheck]:
    """All path and git edge case checks; never raises."""
    return [
        *central_checks(config, workspace, env, platform),
        *workspace_checks(config, workspace, env),
        environment_check(env),
    ]


def lines(checks: Iterable[GitCheck]) -> list[str]:
    """Text lines for ``doctor``: one per check, plus a ``fix:`` line for a warning."""
    out: list[str] = []
    for check in checks:
        out.append(f"{check.check}: {check.status}, {check.detail}")
        if check.status == "warn" and check.hint:
            out.append(f"  fix: {check.hint}")
    return out
