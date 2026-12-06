"""Shared fixtures for the CI gate tests: real temporary git repositories built with plumbing.

``commit_files`` writes commits without a work tree (a temporary index), so any mode
(``100755``, ``120000`` symlinks, ``160000`` submodules) and any path git accepts (spaces,
unicode, newlines, quotes) can be committed on every platform, Windows included.
"""

import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from steersync.config import Config

# path -> content (mode 100644), (mode, content) or None to delete the path. For mode
# 160000 the content is the commit id as ASCII text.
FileSpec = bytes | str | tuple[str, bytes | str] | None
CommitFiles = Callable[..., str]


def git_bytes(*args: str, cwd: Path, env: Mapping[str, str], stdin: bytes | None = None) -> bytes:
    """Run git with byte input and output; raises on failure."""
    completed = subprocess.run(
        ["git", *args], cwd=cwd, env=dict(env), input=stdin, capture_output=True, check=True
    )
    return completed.stdout


def git_text(*args: str, cwd: Path, env: Mapping[str, str]) -> str:
    """Run git and return its standard output, stripped."""
    return git_bytes(*args, cwd=cwd, env=env).decode("utf-8").strip()


def _as_bytes(value: bytes | str) -> bytes:
    return value.encode("utf-8") if isinstance(value, str) else value


def commit_files(
    repo: Path,
    env: Mapping[str, str],
    files: Mapping[str, FileSpec],
    *,
    parent: str | None = None,
    parents: tuple[str, ...] | None = None,
    ref: str | None = "refs/heads/main",
    message: str = "commit",
) -> str:
    """Commit ``files`` on top of ``parent`` (its tree is the starting point); return the id.

    ``parents`` overrides the parent list (for merge commits); the tree still starts from
    ``parent``. ``ref`` is updated to the new commit unless it is None.
    """
    index = Path(git_text("rev-parse", "--absolute-git-dir", cwd=repo, env=env)) / "test-index"
    index_env = {**env, "GIT_INDEX_FILE": str(index)}
    if parent is None:
        git_bytes("read-tree", "--empty", cwd=repo, env=index_env)
    else:
        git_bytes("read-tree", parent, cwd=repo, env=index_env)
    records = bytearray()
    for path, spec in files.items():
        if spec is None:
            records += b"0 " + b"0" * 40 + b"\t" + path.encode("utf-8") + b"\0"
            continue
        mode, content = spec if isinstance(spec, tuple) else ("100644", spec)
        if mode == "160000":
            oid = _as_bytes(content).decode("ascii")
        else:
            oid = (
                git_bytes(
                    "hash-object", "-w", "--stdin", cwd=repo, env=env, stdin=_as_bytes(content)
                )
                .decode("ascii")
                .strip()
            )
        records += f"{mode} {oid}\t".encode("ascii") + path.encode("utf-8") + b"\0"
    git_bytes("update-index", "-z", "--index-info", cwd=repo, env=index_env, stdin=bytes(records))
    tree = git_text("write-tree", cwd=repo, env=index_env)
    index.unlink(missing_ok=True)
    parent_args: list[str] = []
    for p in parents if parents is not None else ((parent,) if parent else ()):
        parent_args += ["-p", p]
    commit = git_text("commit-tree", tree, *parent_args, "-m", message, cwd=repo, env=env)
    if ref is not None:
        git_bytes("update-ref", ref, commit, cwd=repo, env=env)
    return commit


@pytest.fixture
def ci_config() -> Config:
    """Default configuration, with local (file) remotes allowed for test repositories."""
    return Config.model_validate({"remote": {"allow_local": True}})


@pytest.fixture
def make_repo(tmp_path: Path, env: dict[str, str]) -> Callable[..., Path]:
    """Factory: an empty repository under ``tmp_path`` (``bare=True`` for a bare one)."""

    def make(name: str = "repo", *, bare: bool = False) -> Path:
        path = tmp_path / name
        git_bytes("init", "-q", *(["--bare"] if bare else []), str(path), cwd=tmp_path, env=env)
        return path

    return make


@pytest.fixture
def repo(make_repo: Callable[..., Path]) -> Path:
    """An empty, non-bare repository whose default branch is ``main``."""
    return make_repo()
