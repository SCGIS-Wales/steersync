"""A stateful model of one workspace syncing with a real central repository.

Hypothesis drives random sequences of central commits, local edits, pulls, forced pulls,
pushes, pulls that crash midway and restores of the newest backup against a real bare
repository and a real workspace clone, and checks after every step that:

1. a local edit is never lost: it is on disk, or byte identical in a backup that
   ``backups.listing`` returns;
2. after a successful pull without ``--force``, every central file without a local edit
   is on disk with the central content, and nothing else is there but local edits;
3. after a crashed pull, the next pull reports none of the files the crashed pull wrote
   as a conflict (the pull journal reconciles them).

``push`` proposes a branch and never changes ``main`` (merging needs GitLab), so central
changes are modelled by committing to ``main`` from a second clone; the push rule checks
that proposing leaves the workspace untouched.
"""

import os
import shutil
import tempfile
from pathlib import Path
from typing import ClassVar

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from steersync import backups, paths, steering, sync
from steersync.config import Config, load_config
from tests.conftest import PROJECT_REMOTE, PROJECT_SLUG, git

POOL = ("a.md", "b.md", "team/c.md")
STEERING_DIR = Path(".kiro") / "steering"
PUSHED = {"pushed", "already-proposed", "nothing-to-push", "up-to-date"}


def doc(name: str, origin: str) -> bytes:
    return f"---\ninclusion: always\n---\n# {name}\n\n{origin}.\n".encode()


class CrashError(RuntimeError):
    """Stands in for a power cut or a kill in the middle of a pull."""


class SyncMachine(RuleBasedStateMachine):
    base: ClassVar[Path]
    env: ClassVar[dict[str, str]]

    def __init__(self) -> None:
        super().__init__()
        self.dir = Path(tempfile.mkdtemp(dir=self.base)).resolve()
        self.env_ = {**self.env, "XDG_STATE_HOME": str(self.dir / "state")}
        self.counter = 0
        self.central: dict[str, bytes] = {}  # main of the central repository
        # What the user wrote that must be on disk: path -> bytes.
        self.local: dict[str, bytes] = {}
        # Every user edit that must survive, on disk or in a backup: path -> versions.
        self.kept: dict[str, list[bytes]] = {}
        # Files a crashed pull wrote, not touched by the user since.
        self.crash_written: set[str] = set()
        self.pulled = False

    def teardown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    # --- helpers ----------------------------------------------------------------------

    def _next(self, origin: str) -> str:
        self.counter += 1
        return f"{origin} {self.counter}"

    @property
    def target(self) -> Path:
        return self.root / STEERING_DIR

    def _disk(self, relative: str) -> bytes | None:
        path = self.target / relative
        return path.read_bytes() if path.is_file() else None

    def _on_disk(self) -> set[str]:
        if not self.target.is_dir():
            return set()
        return {
            p.relative_to(self.target).as_posix()
            for p in self.target.rglob("*")
            if p.is_file() and not p.name.endswith(".tmp")
        }

    def _backups(self) -> list[backups.Backup]:
        return backups.listing(paths.backup_root(self.env_))

    def _in_backup(self, relative: str, data: bytes) -> bool:
        name = (STEERING_DIR / relative).as_posix()
        for backup in self._backups():
            copy = backup.directory / "files" / name
            if copy.is_file() and copy.read_bytes() == data:
                return True
        return False

    def _user_wrote(self, relative: str, data: bytes | None) -> None:
        """The user replaces their own earlier edit; only backed up versions must stay."""
        older = [b for b in self.kept.get(relative, []) if self._in_backup(relative, b)]
        if data is not None:
            older.append(data)
            self.local[relative] = data
        else:
            self.local.pop(relative, None)
        self.kept[relative] = older
        self.crash_written.discard(relative)

    def _pull(self, *, force: bool = False) -> sync.PullResult:
        return sync.pull(
            self.config,
            workspace_root=self.root,
            env=self.env_,
            include_global=False,
            force=force,
        )

    def _check_clean_pull(self, result: sync.PullResult) -> None:
        conflicts = {c.removeprefix("workspace:steering:") for c in result.conflicts}
        # Invariant 3: files written by a crashed pull are not mistaken for local edits.
        assert not conflicts & self.crash_written, (conflicts, self.crash_written)
        self.crash_written.clear()
        # Invariant 2: central files without a local edit are on disk with central content.
        for relative, data in self.central.items():
            if relative not in self.local:
                assert self._disk(relative) == data, relative
        assert self._on_disk() <= set(self.central) | set(self.local)
        assert conflicts <= set(self.local)

    # --- setup -----------------------------------------------------------------------

    @initialize()
    def setup(self) -> None:
        env = self.env_
        bare = self.dir / "central.git"
        self.work = self.dir / "central-work"
        git("init", "-q", "--bare", str(bare), cwd=self.dir, env=env)
        git("clone", "-q", str(bare), str(self.work), cwd=self.dir, env=env)
        self._commit_central("a.md", doc("a.md", "central 0"))
        project_bare = self.dir / "project.git"
        self.root = self.dir / "project"
        git("init", "-q", "--bare", str(project_bare), cwd=self.dir, env=env)
        git("clone", "-q", str(project_bare), str(self.root), cwd=self.dir, env=env)
        git("remote", "set-url", "origin", PROJECT_REMOTE, cwd=self.root, env=env)
        (self.root / "README.md").write_text("# project\n", encoding="utf-8")
        git("add", "-A", cwd=self.root, env=env)
        git("commit", "-qm", "init", cwd=self.root, env=env)
        config_file = self.dir / "steersync.yaml"
        config_file.write_text(
            f"remote:\n  url: {bare.as_posix()}\n  allow_local: true\n"
            f"paths:\n  cache_dir: {(self.dir / 'cache').as_posix()}\n"
            "git:\n  retry_backoff_seconds: 0\n  retry_max_backoff_seconds: 0\n",
            encoding="utf-8",
        )
        self.config: Config = load_config(env=env, explicit=config_file)

    def _commit_central(self, relative: str, data: bytes | None) -> None:
        path = self.work / "projects" / PROJECT_SLUG / "steering" / relative
        if data is None:
            path.unlink()
            self.central.pop(relative)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            self.central[relative] = data
        git("add", "-A", cwd=self.work, env=self.env_)
        git("commit", "-qm", f"change {relative}", cwd=self.work, env=self.env_)
        git("push", "-q", "origin", "HEAD:main", cwd=self.work, env=self.env_)

    # --- rules -----------------------------------------------------------------------

    @rule(relative=st.sampled_from(POOL), delete=st.booleans())
    def central_change(self, relative: str, delete: bool) -> None:
        if delete and relative in self.central and len(self.central) > 1:
            self._commit_central(relative, None)
        else:
            self._commit_central(relative, doc(relative, self._next("central")))

    @rule(relative=st.sampled_from(POOL), delete=st.booleans())
    def local_edit(self, relative: str, delete: bool) -> None:
        path = self.target / relative
        if delete:
            if path.is_file():
                path.unlink()
                self._user_wrote(relative, None)
            return
        data = doc(relative, self._next("local"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self._user_wrote(relative, data)

    @rule()
    def pull(self) -> None:
        result = self._pull()
        self.pulled = True
        self._check_clean_pull(result)

    @rule()
    def forced_pull(self) -> None:
        result = self._pull(force=True)
        self.pulled = True
        self.crash_written.clear()
        for relative, data in self.central.items():
            assert self._disk(relative) == data, relative
        for relative in result.backups:
            assert Path(relative).is_dir()
        # Local edits of files the central repository does not have are left alone;
        # the rest were overwritten after a backup (invariant 1 checks the backup).
        self.local = {
            relative: data
            for relative, data in self.local.items()
            if relative not in self.central and self._disk(relative) == data
        }

    @rule(
        changed=st.sampled_from(POOL),
        writes=st.integers(min_value=0, max_value=2),
        moves_on=st.booleans(),
    )
    def crashed_pull(self, changed: str, writes: int, moves_on: bool) -> None:
        """The central repository changes ``changed``, then a pull dies after ``writes``
        files, or before its lock when it has fewer to write. With ``moves_on`` the central repository then changes every file the pull
        wrote, so a lost record of those writes would show as a false conflict."""
        self._commit_central(changed, doc(changed, self._next("central")))
        real = steering._atomic_write
        done: list[str] = []
        target = self.target.resolve()

        def flaky(path: Path, data: bytes, *, mode: int = steering.FILE_MODE) -> None:
            if path.suffix == ".md":
                if len(done) >= writes:
                    raise CrashError(path.name)
                done.append(path.resolve().relative_to(target).as_posix())
            real(path, data, mode=mode)

        def no_lock(*args: object, **kwargs: object) -> None:
            raise CrashError("lock")  # the files are written, the record is not

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(steering, "_atomic_write", flaky)
            patch.setattr(sync, "write_lock", no_lock)
            with pytest.raises(CrashError):
                self._pull()
        self.crash_written.update(done)
        if moves_on:
            for relative in done:
                if relative in self.central:
                    self._commit_central(relative, doc(relative, self._next("central")))

    @precondition(lambda self: self.pulled)
    @rule()
    def push(self) -> None:
        before = {relative: self._disk(relative) for relative in self._on_disk()}
        result = sync.push(self.config, workspace_root=self.root, env=self.env_)
        assert result.status in PUSHED, result
        assert {relative: self._disk(relative) for relative in self._on_disk()} == before

    @rule()
    def restore_last_backup(self) -> None:
        found = self._backups()
        if not found:
            return
        latest = found[0]
        prefix = STEERING_DIR.as_posix() + "/"
        items = {
            item.path.removeprefix(prefix): (latest.directory / "files" / item.path).read_bytes()
            for item in latest.items
            if not item.created
        }
        backups.restore(latest, workspace=self.root)
        for relative, data in items.items():
            assert self._disk(relative) == data
            self.local[relative] = data
            self.kept.setdefault(relative, []).append(data)
            self.crash_written.discard(relative)

    # --- invariants ------------------------------------------------------------------

    @invariant()
    def local_edits_are_never_lost(self) -> None:
        if not hasattr(self, "root"):
            return
        for relative, versions in self.kept.items():
            for data in versions:
                assert self._disk(relative) == data or self._in_backup(relative, data), (
                    relative,
                    data,
                )
        for relative, data in self.local.items():
            assert self._disk(relative) == data, relative

    @invariant()
    def no_temporary_files_left(self) -> None:
        if hasattr(self, "root") and self.target.is_dir():
            assert not list(self.target.rglob("*.tmp"))


def test_sync_state_machine(tmp_path: Path, env: dict[str, str]) -> None:
    SyncMachine.base = tmp_path
    SyncMachine.env = {**env, "PATH": os.environ.get("PATH", "")}
    run_state_machine_as_test(
        SyncMachine,
        settings=settings(
            max_examples=12,
            stateful_step_count=12,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
        ),
    )


# --- a finding of the model, pinned as a plain test ----------------------------------------


def test_restore_keeps_a_newer_local_edit(
    config: Config, env: dict[str, str], project: Path, central: Path, central_commit: object
) -> None:
    sync.pull(config, workspace_root=project, env=env, include_global=False)
    local = project / STEERING_DIR / "python.md"
    local.write_text("# Mine, first\n")
    # A forced pull backs up the first edit and overwrites it.
    sync.pull(config, workspace_root=project, env=env, include_global=False, force=True)
    local.write_text("# Mine, second\n")  # a newer edit, after the forced pull
    latest = backups.listing(paths.backup_root(env))[0]
    backups.restore(latest, workspace=project)
    assert local.read_text() == "# Mine, first\n"
    kept = [
        backup
        for backup in backups.listing(paths.backup_root(env))
        if (backup.directory / "files" / STEERING_DIR / "python.md").is_file()
        and (backup.directory / "files" / STEERING_DIR / "python.md").read_text()
        == "# Mine, second\n"
    ]
    assert kept, "the newer edit is neither on disk nor in a backup"
