"""The write ahead journal that lets a pull interrupted midway finish its record."""

import json
import logging
import os
from pathlib import Path

import pytest

from steersync import steering, sync
from steersync.config import Config
from steersync.paths import global_lock_path, global_steering_dir
from steersync.steering import ChangePlan, JournalEntry, file_digest, journal_path
from tests.conftest import CentralCommit, central_global, posix_only

NAMES = ("a.md", "b.md", "c.md", "d.md")


def doc(name: str, version: int) -> str:
    return f"---\ninclusion: always\n---\n# {name}\n\nVersion {version}.\n"


def publish(version: int, names: tuple[str, ...] = NAMES):  # type: ignore[no-untyped-def]
    def mutate(work: Path) -> None:
        directory = central_global(work)
        directory.mkdir(parents=True, exist_ok=True)
        for name in names:
            (directory / name).write_text(doc(name, version))

    return mutate


class CrashError(RuntimeError):
    pass


def crash_after(monkeypatch: pytest.MonkeyPatch, writes: int) -> list[str]:
    """Make the steering file write after ``writes`` successful ones raise."""
    real = steering._atomic_write
    done: list[str] = []

    def flaky(path: Path, data: bytes, *, mode: int = steering.FILE_MODE) -> None:
        if path.suffix == ".md":
            if len(done) >= writes:
                raise CrashError(path.name)
            done.append(path.name)
        real(path, data, mode=mode)

    monkeypatch.setattr(steering, "_atomic_write", flaky)
    return done


def test_interrupted_pull_is_recovered_without_false_conflicts(
    config: Config,
    env: dict[str, str],
    central: Path,
    central_commit: CentralCommit,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    central_commit(publish(1))
    sync.pull(config, workspace_root=None, env=env)
    lock = global_lock_path(config, env)
    target = global_steering_dir(config, env)

    central_commit(publish(2))
    done = crash_after(monkeypatch, 2)
    with pytest.raises(CrashError):
        sync.pull(config, workspace_root=None, env=env)
    monkeypatch.undo()
    assert len(done) == 2
    assert journal_path(lock).is_file()
    journal = json.loads(journal_path(lock).read_text())
    assert set(journal["collections"]["steering"]["writes"]) == set(NAMES)

    # The central repository moves on before the next pull: files written by the
    # interrupted pull must count as clean updates, not as local edits.
    central_commit(publish(3))
    with caplog.at_level(logging.WARNING):
        result = sync.pull(config, workspace_root=None, env=env)
    assert "finished recovering an interrupted pull (2 files)" in caplog.text
    assert not result.conflicts
    assert not journal_path(lock).exists()
    for name in NAMES:
        assert (target / name).read_text() == doc(name, 3)
    assert sync.pull(config, workspace_root=None, env=env).change_count == 0


def test_journal_is_removed_after_a_complete_pull(
    config: Config, env: dict[str, str], central: Path, central_commit: CentralCommit
) -> None:
    central_commit(publish(1))
    sync.pull(config, workspace_root=None, env=env)
    assert not journal_path(global_lock_path(config, env)).exists()


def test_status_recovers_the_journal_too(
    config: Config,
    env: dict[str, str],
    central: Path,
    central_commit: CentralCommit,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    central_commit(publish(1))
    sync.pull(config, workspace_root=None, env=env)
    central_commit(publish(2))
    crash_after(monkeypatch, 1)
    with pytest.raises(CrashError):
        sync.pull(config, workspace_root=None, env=env)
    monkeypatch.undo()
    central_commit(publish(3))
    status = sync.status(config, workspace_root=None, env=env)
    assert status.global_["steering"].conflict == ()
    assert len(status.global_["steering"].update) == len(NAMES)
    assert not journal_path(global_lock_path(config, env)).exists()


def test_recover_reconciles_writes_and_deletes(tmp_path: Path) -> None:
    lock = tmp_path / "state" / "lock.json"
    target = tmp_path / "kiro"
    target.mkdir()
    old = {"kept.md": file_digest(b"old\n"), "gone.md": file_digest(b"x\n"), "still.md": "h"}
    steering.write_lock(lock, remote="r", commit="c1", collections={"steering": old})
    (target / "kept.md").write_text("new\n")  # written before the crash
    (target / "late.md").write_text("old\n")  # not yet written
    (target / "still.md").write_text("x\n")  # delete not reached
    entry = JournalEntry(
        target,
        {"kept.md": file_digest(b"new\n"), "late.md": file_digest(b"new\n")},
        ("gone.md", "still.md"),
    )
    steering.write_journal(lock, remote="r", commit="c2", collections={"steering": entry})
    assert steering.recover_journal(lock) == 2
    files = steering.lock_hashes(steering.read_lock(lock))
    assert files == {"kept.md": file_digest(b"new\n"), "still.md": "h"}
    assert steering.read_lock(lock)["commit"] == "c1"
    assert steering.recover_journal(lock) is None


def test_recover_without_a_lock_uses_the_journal(tmp_path: Path) -> None:
    lock = tmp_path / "lock.json"
    target = tmp_path / "kiro"
    target.mkdir()
    (target / "a.md").write_text("a\n")
    entry = JournalEntry(target, {"a.md": file_digest(b"a\n")}, ())
    steering.write_journal(lock, remote="r", commit="c2", collections={"new": entry})
    assert steering.recover_journal(lock) == 1
    record = steering.read_lock(lock)
    assert record["commit"] == "c2"
    assert steering.lock_hashes(record, "new") == {"a.md": file_digest(b"a\n")}


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        '{"schema_version": 99}',
        '{"schema_version": 1, "remote": "r", "collections": []}',
        '{"schema_version": 1, "remote": "r", "commit": 5, "collections": {}}',
        '{"schema_version": 1, "remote": "r", "collections": {"s": 1}}',
        (
            '{"schema_version": 1, "remote": "r", "collections": {"s": {"target_dir": "/t", '
            '"writes": {}, "deletes": [1]}}}'
        ),
        (
            '{"schema_version": 1, "remote": "r", "collections": {"s": {"target_dir": "/t", '
            '"writes": {"../escape.md": "h"}, "deletes": []}}}'
        ),
    ],
)
def test_damaged_journal_is_set_aside(
    tmp_path: Path, content: str, caplog: pytest.LogCaptureFixture
) -> None:
    lock = tmp_path / "lock.json"
    steering.write_lock(lock, remote="r", commit="c", collections={"s": {"a.md": "h"}})
    journal_path(lock).write_text(content)
    with caplog.at_level(logging.WARNING):
        assert steering.recover_journal(lock) is None
    assert "is damaged" in caplog.text
    assert not journal_path(lock).exists()
    assert journal_path(lock).with_name("lock.json.journal.json.damaged").read_text() == content
    assert steering.lock_hashes(steering.read_lock(lock), "s") == {"a.md": "h"}


def test_planned_entry_matches_apply_plan(tmp_path: Path) -> None:
    source = {"a.md": b"a", "b.md": b"b", "c.md": b"c"}
    plan = ChangePlan(("a.md",), ("b.md",), ("old.md",), ("c.md", "mine.md"), (), ())
    plain = steering.planned_entry(tmp_path, source, plan, force=False)
    assert set(plain.writes) == {"a.md", "b.md"}
    assert plain.deletes == ("old.md",)
    forced = steering.planned_entry(tmp_path, source, plan, force=True)
    assert set(forced.writes) == {"a.md", "b.md", "c.md"}
    assert forced.deletes == ("old.md", "mine.md")


@posix_only
def test_atomic_write_fsyncs_the_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    real = os.fsync

    def record(fd: int) -> None:
        synced.append(fd)
        real(fd)

    monkeypatch.setattr(os, "fsync", record)
    opened: list[str] = []
    real_open = os.open

    def track(path: str | os.PathLike[str], flags: int, *args: int) -> int:
        fd = real_open(path, flags, *args)
        if Path(path) == tmp_path / "sub":
            opened.append(str(fd))
        return fd

    monkeypatch.setattr(os, "open", track)
    steering._atomic_write(tmp_path / "sub" / "f.md", b"x")
    assert (tmp_path / "sub" / "f.md").read_bytes() == b"x"
    assert len(synced) == 2  # the file, then its directory
    assert [str(fd) for fd in synced[1:]] == opened


def test_directory_fsync_is_best_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steering._fsync_directory(tmp_path / "missing")

    def fail(fd: int) -> None:
        raise OSError("not supported")

    monkeypatch.setattr(os, "fsync", fail)
    steering._fsync_directory(tmp_path)
    monkeypatch.setattr(os, "name", "nt")
    steering._fsync_directory(tmp_path)
