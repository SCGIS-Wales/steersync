"""Read-only git queries for the CI gate: changed files, trees, blobs, ancestry, trial merges.

Every call goes through :func:`steersync.gitops.run_git`, which decodes git's output as text
with the platform code page and universal newlines. Paths are therefore never read with
``-z``: git is told to C-quote them (``core.quotePath=true``), so every path arrives as
plain ASCII whatever the code page, and :func:`unquote_path` turns the escapes back into
the exact UTF-8 name (newlines, tabs, quotes and non-ASCII included). Blob content is not
read from standard output either: ``git unpack-file`` writes it to a temporary file whose
bytes are read back unchanged.

None of these functions touch the work tree or the index of ``repo``.
"""

import logging
import os
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import cast, get_args

from steersync.ci.model import Change, ChangeStatus
from steersync.config import Config
from steersync.errors import GitError
from steersync.gitops import git_environment, git_version, run_git

log = logging.getLogger(__name__)

MR_REF_PREFIX = "refs/steersync-ci/mr"
MIN_MERGE_TREE_VERSION = (2, 38)

_STATUSES: frozenset[str] = frozenset(get_args(ChangeStatus))
_VERSION_RE = re.compile(r"(\d+)\.(\d+)")
_SIMPLE_ESCAPES = {
    "a": 0x07,
    "b": 0x08,
    "t": 0x09,
    "n": 0x0A,
    "v": 0x0B,
    "f": 0x0C,
    "r": 0x0D,
    '"': 0x22,
    "\\": 0x5C,
}


def _env(env: Mapping[str, str] | None) -> dict[str, str]:
    """The git environment: no prompts, C locale, and C-quoted (pure ASCII) paths."""
    return git_environment(
        os.environ if env is None else env, extra_config=[("core.quotePath", "true")]
    )


def unquote_path(text: str) -> str:
    """Decode a path as git prints it with ``core.quotePath=true``.

    An unusual path is wrapped in double quotes with C escapes (``\\n``, ``\\t``,
    ``\\"``, ``\\\\``) and octal escapes for every byte outside printable ASCII; the
    bytes are decoded as UTF-8 (invalid sequences become U+FFFD). Other paths are as is.
    """
    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return text
    body = text[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        char = body[i]
        if char != "\\":
            out += char.encode("utf-8")
            i += 1
            continue
        nxt = body[i + 1 : i + 2]
        if nxt in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[nxt])
            i += 2
        elif re.fullmatch(r"[0-3][0-7]{2}", body[i + 1 : i + 4]):
            out.append(int(body[i + 1 : i + 4], 8))
            i += 4
        else:
            msg = f"cannot decode the quoted path {text!r}"
            raise GitError(msg)
    return out.decode("utf-8", errors="replace")


def _lines(output: str) -> list[str]:
    return [line for line in output.split("\n") if line]


def _parse_raw(line: str) -> Change:
    meta, sep, path = line.partition("\t")
    fields = meta.split()
    if not sep or len(fields) != 5 or not fields[0].startswith(":"):
        msg = f"unexpected git diff output: {line!r}"
        raise GitError(msg)
    old_mode, new_mode, _old_blob, new_blob, status = fields
    if status not in _STATUSES:
        msg = f"unexpected change status {status!r} for {unquote_path(path)}"
        raise GitError(msg)
    return Change(
        path=unquote_path(path),
        status=cast(ChangeStatus, status),
        old_mode=old_mode[1:],
        new_mode=new_mode,
        new_blob=new_blob,
    )


def changed_files(
    config: Config,
    repo: Path,
    base: str,
    head: str = "HEAD",
    env: Mapping[str, str] | None = None,
) -> tuple[Change, ...]:
    """Every path that differs between ``base`` and ``head``, renames split into A and D.

    Runs the plumbing ``git diff-tree -r --raw --no-renames`` (the equivalent of
    ``git diff --raw --no-renames`` that ignores user diff configuration). A type change
    (file to symlink, for example) has status ``T``; a deleted path's ``new_blob`` is the
    all zero object id.
    """
    result = run_git(
        config,
        [
            "diff-tree",
            "-r",
            "--raw",
            "--no-renames",
            "--no-abbrev",
            "--no-commit-id",
            "--no-ext-diff",
            resolve(config, repo, base, env),
            resolve(config, repo, head, env),
        ],
        cwd=repo,
        env=_env(env),
    )
    return tuple(_parse_raw(line) for line in _lines(result.stdout))


def read_tree(
    config: Config, repo: Path, ref: str, env: Mapping[str, str] | None = None
) -> dict[str, tuple[str, str]]:
    """Every entry of the tree of ``ref``, recursively: path -> (mode, object id).

    Submodules appear with mode ``160000`` and their commit id.
    """
    result = run_git(
        config,
        ["ls-tree", "-r", "--full-tree", resolve(config, repo, ref, env)],
        cwd=repo,
        env=_env(env),
    )
    entries: dict[str, tuple[str, str]] = {}
    for line in _lines(result.stdout):
        meta, sep, path = line.partition("\t")
        fields = meta.split()
        if not sep or len(fields) != 3:
            msg = f"unexpected git ls-tree output: {line!r}"
            raise GitError(msg)
        entries[unquote_path(path)] = (fields[0], fields[2])
    return entries


def blob_bytes(
    config: Config, repo: Path, blob: str, env: Mapping[str, str] | None = None
) -> bytes:
    """The exact content of ``blob``, byte for byte (no newline or code page conversion)."""
    gitdir = run_git(
        config, ["rev-parse", "--absolute-git-dir"], cwd=repo, env=_env(env)
    ).stdout.strip()
    with tempfile.TemporaryDirectory(prefix="steersync-blob-") as scratch:
        name = run_git(
            config,
            [f"--git-dir={gitdir}", "unpack-file", blob],
            cwd=Path(scratch),
            env=_env(env),
        ).stdout.strip()
        return (Path(scratch) / name).read_bytes()


def blobs_bytes(
    config: Config, repo: Path, blobs: Iterable[str], env: Mapping[str, str] | None = None
) -> dict[str, bytes]:
    """The exact content of every blob in ``blobs``: object id -> bytes.

    Like :func:`blob_bytes`, with the git directory looked up once for all of them.
    """
    wanted = list(dict.fromkeys(blobs))
    if not wanted:
        return {}
    gitdir = run_git(
        config, ["rev-parse", "--absolute-git-dir"], cwd=repo, env=_env(env)
    ).stdout.strip()
    contents: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory(prefix="steersync-blob-") as scratch:
        for blob in wanted:
            name = run_git(
                config,
                [f"--git-dir={gitdir}", "unpack-file", blob],
                cwd=Path(scratch),
                env=_env(env),
            ).stdout.strip()
            unpacked = Path(scratch) / name
            contents[blob] = unpacked.read_bytes()
            unpacked.unlink()
    return contents


def resolve(config: Config, repo: Path, ref: str, env: Mapping[str, str] | None = None) -> str:
    """The commit id ``ref`` names; raises :class:`GitError` when it names no commit."""
    if ref.startswith("-"):
        msg = f"invalid revision {ref!r}"
        raise GitError(msg)
    result = run_git(
        config,
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
        cwd=repo,
        env=_env(env),
        check=False,
    )
    if result.returncode != 0:
        msg = f"{ref!r} does not name a commit"
        raise GitError(msg)
    return result.stdout.strip()


def is_ancestor(
    config: Config,
    repo: Path,
    ancestor: str,
    descendant: str,
    env: Mapping[str, str] | None = None,
) -> bool:
    """True when ``ancestor`` is reachable from ``descendant`` (a commit is its own ancestor)."""
    result = run_git(
        config,
        [
            "merge-base",
            "--is-ancestor",
            resolve(config, repo, ancestor, env),
            resolve(config, repo, descendant, env),
        ],
        cwd=repo,
        env=_env(env),
        check=False,
    )
    if result.returncode in (0, 1):
        return result.returncode == 0
    msg = f"git merge-base failed ({result.returncode}): {result.stderr.strip()}"
    raise GitError(msg)


def _version_tuple(text: str) -> tuple[int, int]:
    match = _VERSION_RE.search(text)
    if match is None:
        msg = f"cannot read the git version from {text!r}"
        raise GitError(msg)
    return int(match.group(1)), int(match.group(2))


def merge_conflicts(
    config: Config,
    repo: Path,
    target: str,
    head: str,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """The paths a merge of ``head`` into ``target`` would conflict on (empty when clean).

    A trial merge with ``git merge-tree --write-tree`` (git 2.38 or later): it writes
    objects only, never the work tree, the index or a ref.
    """
    version = git_version(config, env=_env(env))
    if _version_tuple(version) < MIN_MERGE_TREE_VERSION:
        msg = (
            f"the trial merge needs git {'.'.join(map(str, MIN_MERGE_TREE_VERSION))} or later "
            f"(found {version!r})"
        )
        raise GitError(msg)
    result = run_git(
        config,
        [
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            resolve(config, repo, target, env),
            resolve(config, repo, head, env),
        ],
        cwd=repo,
        env=_env(env),
        check=False,
    )
    if result.returncode not in (0, 1):
        msg = f"git merge-tree failed ({result.returncode}): {result.stderr.strip()}"
        raise GitError(msg)
    if result.returncode == 0:
        return ()
    paths = [unquote_path(line) for line in _lines(result.stdout)[1:]]  # first line: tree
    return tuple(dict.fromkeys(paths))


def fetch_mr_heads(
    config: Config,
    repo: Path,
    iids: Sequence[int],
    remote: str = "origin",
    env: Mapping[str, str] | None = None,
) -> dict[int, str]:
    """Fetch GitLab's ``refs/merge-requests/<iid>/head`` into ``refs/steersync-ci/mr/<iid>``.

    Returns iid -> commit id for every merge request whose head ref exists on ``remote``;
    a missing ref is skipped with a debug log. One ``ls-remote`` and one ``fetch``, both
    retried on transient network failures.
    """
    if remote.startswith("-"):
        msg = f"invalid remote {remote!r}"
        raise GitError(msg)
    wanted = {f"refs/merge-requests/{iid}/head": iid for iid in dict.fromkeys(iids)}
    if not wanted:
        return {}
    listed = run_git(
        config,
        ["ls-remote", "--refs", "--", remote, *wanted],
        cwd=repo,
        env=_env(env),
        retries=config.git.retries,
    )
    present: set[int] = set()
    for line in _lines(listed.stdout):
        _oid, _, ref = line.partition("\t")
        if ref in wanted:
            present.add(wanted[ref])
    for ref, iid in wanted.items():
        if iid not in present:
            log.debug("merge request %d has no %s on %s; skipped", iid, ref, remote)
    if not present:
        return {}
    order = [iid for iid in wanted.values() if iid in present]
    run_git(
        config,
        [
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--",
            remote,
            *(f"+refs/merge-requests/{iid}/head:{MR_REF_PREFIX}/{iid}" for iid in order),
        ],
        cwd=repo,
        env=_env(env),
        retries=config.git.retries,
    )
    return {iid: resolve(config, repo, f"{MR_REF_PREFIX}/{iid}", env) for iid in order}
