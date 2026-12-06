"""steersync.ci.gitio against real temporary git repositories."""

import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from steersync import gitops
from steersync.ci import gitio
from steersync.ci.model import Change
from steersync.config import Config
from steersync.errors import GitError
from steersync.gitops import GitResult
from tests.ci.conftest import commit_files, git_text

ZERO = "0" * 40
# Git for Windows quotes and decodes tab, quote and line break names differently, and
# Windows file systems cannot hold them; the gate runs on Linux runners.
_WINDOWS = sys.platform == "win32"
ODD_NAMES = (
    "dir with space/file name.md",
    "ünïcödé/日本語.md",
    *(
        ()
        if _WINDOWS
        else ("line\nbreak.md", "tab\there.md", 'quote"and.md', "carriage\rreturn.md")
    ),
)


def test_changed_files_adds_modifies_deletes_and_modes(
    repo: Path, env: dict[str, str], ci_config: Config
) -> None:
    base = commit_files(
        repo,
        env,
        {
            "keep.md": "same\n",
            "edit.md": "old\n",
            "gone.md": "bye\n",
            "run.sh": "echo\n",
            "link": "target.md",
        },
    )
    head = commit_files(
        repo,
        env,
        {
            "edit.md": "new\n",
            "gone.md": None,
            "added.md": "hi\n",
            "run.sh": ("100755", "echo\n"),
            "link": ("120000", "target.md"),
        },
        parent=base,
    )
    changes = {c.path: c for c in gitio.changed_files(ci_config, repo, base, head, env)}
    assert set(changes) == {"edit.md", "gone.md", "added.md", "run.sh", "link"}
    added = changes["added.md"]
    assert (added.status, added.old_mode, added.new_mode) == ("A", "000000", "100644")
    assert gitio.blob_bytes(ci_config, repo, added.new_blob, env) == b"hi\n"
    assert changes["edit.md"].status == "M"
    assert changes["gone.md"] == Change("gone.md", "D", "100644", "000000", ZERO)
    assert (changes["run.sh"].status, changes["run.sh"].new_mode) == ("M", "100755")
    assert (changes["link"].status, changes["link"].new_mode) == ("T", "120000")
    assert gitio.blob_bytes(ci_config, repo, changes["link"].new_blob, env) == b"target.md"


def test_changed_files_defaults_to_head(repo: Path, env: dict[str, str], ci_config: Config) -> None:
    base = commit_files(repo, env, {"a.md": "a"})
    commit_files(repo, env, {"b.md": "b"}, parent=base)
    git_text("symbolic-ref", "HEAD", "refs/heads/main", cwd=repo, env=env)
    assert [c.path for c in gitio.changed_files(ci_config, repo, base, env=env)] == ["b.md"]


def test_changed_files_handles_odd_names(
    repo: Path, env: dict[str, str], ci_config: Config
) -> None:
    base = commit_files(repo, env, {"plain.md": "x"})
    head = commit_files(repo, env, dict.fromkeys(ODD_NAMES, "odd\n"), parent=base)
    changes = gitio.changed_files(ci_config, repo, base, head, env)
    assert sorted(c.path for c in changes) == sorted(ODD_NAMES)
    assert {c.status for c in changes} == {"A"}
    tree = gitio.read_tree(ci_config, repo, head, env)
    assert set(tree) == {"plain.md", *ODD_NAMES}


def test_changed_files_renames_are_split(
    repo: Path, env: dict[str, str], ci_config: Config
) -> None:
    text = "a long enough body to be detected as a rename by git\n" * 5
    base = commit_files(repo, env, {"old.md": text})
    head = commit_files(repo, env, {"old.md": None, "new.md": text}, parent=base)
    statuses = {c.path: c.status for c in gitio.changed_files(ci_config, repo, base, head, env)}
    assert statuses == {"old.md": "D", "new.md": "A"}


def test_read_tree_lists_modes_and_submodules(
    repo: Path, env: dict[str, str], ci_config: Config
) -> None:
    inner = commit_files(repo, env, {"x": "x"}, ref=None)
    head = commit_files(
        repo,
        env,
        {
            "a/b/c.md": "c",
            "tool.sh": ("100755", "#!/bin/sh\n"),
            "link": ("120000", "a/b/c.md"),
            "sub": ("160000", inner),
        },
    )
    tree = gitio.read_tree(ci_config, repo, "main", env)
    assert tree["sub"] == ("160000", inner)
    assert tree["tool.sh"][0] == "100755"
    assert tree["link"][0] == "120000"
    assert gitio.blob_bytes(ci_config, repo, tree["a/b/c.md"][1], env) == b"c"
    assert gitio.resolve(ci_config, repo, "main", env) == head


def test_blob_bytes_is_exact(repo: Path, env: dict[str, str], ci_config: Config) -> None:
    raw = b"crlf\r\nlone\rnul\x00high\xff\xfe\x81\x8d end"
    head = commit_files(repo, env, {"bin.dat": raw})
    blob = gitio.read_tree(ci_config, repo, head, env)["bin.dat"][1]
    assert gitio.blob_bytes(ci_config, repo, blob, env) == raw


def test_blob_bytes_unknown_object(repo: Path, env: dict[str, str], ci_config: Config) -> None:
    commit_files(repo, env, {"a": "a"})
    with pytest.raises(GitError):
        gitio.blob_bytes(ci_config, repo, "1" * 40, env)


def test_resolve_rejects_unknown_and_option_like(
    repo: Path, env: dict[str, str], ci_config: Config
) -> None:
    commit_files(repo, env, {"a": "a"})
    with pytest.raises(GitError, match="does not name a commit"):
        gitio.resolve(ci_config, repo, "no-such-branch", env)
    with pytest.raises(GitError, match="invalid revision"):
        gitio.resolve(ci_config, repo, "--all", env)


def test_is_ancestor(repo: Path, env: dict[str, str], ci_config: Config) -> None:
    first = commit_files(repo, env, {"a": "1"})
    second = commit_files(repo, env, {"a": "2"}, parent=first)
    side = commit_files(repo, env, {"b": "1"}, parent=first, ref="refs/heads/side")
    assert gitio.is_ancestor(ci_config, repo, first, second, env)
    assert gitio.is_ancestor(ci_config, repo, second, second, env)
    assert not gitio.is_ancestor(ci_config, repo, second, first, env)
    assert not gitio.is_ancestor(ci_config, repo, "main", "side", env)
    assert gitio.is_ancestor(ci_config, repo, first, side, env)


def test_is_ancestor_other_failure_raises(
    repo: Path, env: dict[str, str], ci_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = commit_files(repo, env, {"a": "1"})
    real = gitops.run_git

    def broken(config: Config, args: list[str], **kwargs: object) -> GitResult:
        if args[0] == "merge-base":
            return GitResult(128, "", "fatal: broken")
        return real(config, args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gitio, "run_git", broken)
    with pytest.raises(GitError, match="broken"):
        gitio.is_ancestor(ci_config, repo, first, first, env)


def test_merge_conflicts_clean(repo: Path, env: dict[str, str], ci_config: Config) -> None:
    base = commit_files(repo, env, {"a.md": "a\n", "b.md": "b\n"})
    target = commit_files(repo, env, {"a.md": "A\n"}, parent=base)
    head = commit_files(repo, env, {"b.md": "B\n"}, parent=base, ref="refs/heads/mr")
    assert gitio.merge_conflicts(ci_config, repo, target, head, env) == ()


def test_merge_conflicts_reports_paths_without_touching_repo(
    repo: Path, env: dict[str, str], ci_config: Config
) -> None:
    odd = "odd name.md" if _WINDOWS else "odd name\n.md"
    base = commit_files(repo, env, {"shared.md": "line\n", odd: "x\n", "fine.md": "f\n"})
    target = commit_files(repo, env, {"shared.md": "ours\n", odd: "ours\n"}, parent=base)
    head = commit_files(
        repo,
        env,
        {"shared.md": "theirs\n", odd: "theirs\n", "fine.md": "g\n"},
        parent=base,
        ref="refs/heads/mr",
    )
    refs_before = git_text("for-each-ref", cwd=repo, env=env)
    conflicts = gitio.merge_conflicts(ci_config, repo, "main", "mr", env)
    assert sorted(conflicts) == sorted(["shared.md", odd])
    assert git_text("for-each-ref", cwd=repo, env=env) == refs_before
    assert not (repo / ".git" / "index").exists()
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert target != head


def test_merge_conflicts_needs_recent_git(
    repo: Path, env: dict[str, str], ci_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitio, "git_version", lambda *a, **k: "git version 2.37.1")
    with pytest.raises(GitError, match=r"2\.38 or later"):
        gitio.merge_conflicts(ci_config, repo, "a", "b", env)
    monkeypatch.setattr(gitio, "git_version", lambda *a, **k: "unexpected")
    with pytest.raises(GitError, match="cannot read the git version"):
        gitio.merge_conflicts(ci_config, repo, "a", "b", env)


def test_merge_conflicts_unrelated_histories_raise(
    repo: Path, env: dict[str, str], ci_config: Config
) -> None:
    one = commit_files(repo, env, {"a": "1"})
    two = commit_files(repo, env, {"a": "2"}, ref="refs/heads/other")
    with pytest.raises(GitError, match="merge-tree failed"):
        gitio.merge_conflicts(ci_config, repo, one, two, env)


def test_fetch_mr_heads(
    make_repo: Callable[..., Path], repo: Path, env: dict[str, str], ci_config: Config
) -> None:
    remote = make_repo("remote.git", bare=True)
    base = commit_files(remote, env, {"a.md": "a"})
    mr7 = commit_files(remote, env, {"b.md": "b"}, parent=base, ref="refs/merge-requests/7/head")
    git_text("remote", "add", "origin", str(remote), cwd=repo, env=env)
    heads = gitio.fetch_mr_heads(ci_config, repo, [7, 8, 7], env=env)
    assert heads == {7: mr7}
    assert git_text("rev-parse", "refs/steersync-ci/mr/7", cwd=repo, env=env) == mr7
    assert gitio.fetch_mr_heads(ci_config, repo, [9], env=env) == {}
    assert gitio.fetch_mr_heads(ci_config, repo, [], env=env) == {}
    with pytest.raises(GitError, match="invalid remote"):
        gitio.fetch_mr_heads(ci_config, repo, [7], remote="--upload-pack=x", env=env)


@pytest.mark.parametrize(
    ("quoted", "plain"),
    [
        ("simple.md", "simple.md"),
        ('"a\\tb"', "a\tb"),
        ('"\\303\\274.md"', "ü.md"),
        ('"\\a\\b\\v\\f\\r\\n\\"\\\\"', '\a\b\v\f\r\n"\\'),
        ('"\\377"', "�"),
        ('"', '"'),
    ],
)
def test_unquote_path(quoted: str, plain: str) -> None:
    assert gitio.unquote_path(quoted) == plain


def test_unquote_path_rejects_bad_escape() -> None:
    with pytest.raises(GitError):
        gitio.unquote_path('"\\q"')


def test_parse_raw_rejects_garbage() -> None:
    with pytest.raises(GitError, match="unexpected git diff output"):
        gitio._parse_raw("nonsense")
    with pytest.raises(GitError, match="unexpected change status"):
        gitio._parse_raw(f":100644 100644 {ZERO} {ZERO} X\tp")


def test_read_tree_rejects_garbage(
    repo: Path, env: dict[str, str], ci_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = commit_files(repo, env, {"a": "a"})
    real = gitops.run_git

    def garbled(config: Config, args: list[str], **kwargs: object) -> GitResult:
        if args[0] == "ls-tree":
            return GitResult(0, "garbage line\n", "")
        return real(config, args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gitio, "run_git", garbled)
    with pytest.raises(GitError, match="unexpected git ls-tree output"):
        gitio.read_tree(ci_config, repo, head, env)
