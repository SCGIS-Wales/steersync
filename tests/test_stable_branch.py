"""The default branch template: one proposal branch, and so one merge request, per project
and user. Every push updates it in place (guarded by ``--force-with-lease``); identical
content pushes nothing; the ``-{hash}`` branches of older versions are replaced."""

from pathlib import Path

import pytest

from steersync import fleet, gitops, proposal_state, sync
from steersync.config import Config, load_config
from steersync.errors import GitError
from tests.conftest import HASHED_BRANCH, PROJECT_SLUG, git

BRANCH = f"kiro-config/{PROJECT_SLUG}/tester"
LEGACY = f"kiro-config/{PROJECT_SLUG}/tester-0a1b2c3d"
THEIRS = f"kiro-config/{PROJECT_SLUG}/someoneelse"


@pytest.fixture
def stable(config_file: Path, env: dict[str, str]) -> Config:
    text = config_file.read_text(encoding="utf-8").replace(HASHED_BRANCH, "")
    config_file.write_text(text, encoding="utf-8")
    config = load_config(env=env, explicit=config_file)
    assert config.branch.stable
    return config


def _note(project: Path, text: str) -> None:
    steering = project / ".kiro" / "steering"
    steering.mkdir(parents=True, exist_ok=True)
    (steering / "note.md").write_text(f"# Note\n\n{text}\n", encoding="utf-8")


def _branches(central: Path, env: dict[str, str]) -> set[str]:
    listed = git("for-each-ref", "--format=%(refname:short)", "refs/heads/", cwd=central, env=env)
    return set(listed.splitlines())


def _head(central: Path, env: dict[str, str], branch: str) -> str:
    return git("rev-parse", f"refs/heads/{branch}", cwd=central, env=env)


def test_every_push_updates_the_one_branch(
    stable: Config, env: dict[str, str], project: Path, central: Path
) -> None:
    _note(project, "One.")
    first = sync.push(stable, workspace_root=project, env=env)
    assert first.status == "pushed"
    assert first.branch == BRANCH
    assert first.message.startswith("pushed ")
    assert f" to {BRANCH}" in first.message
    one = _head(central, env, BRANCH)

    _note(project, "Two.")
    second = sync.push(stable, workspace_root=project, env=env)
    assert second.status == "pushed"
    assert second.branch == BRANCH
    assert second.message.startswith("updated ")
    assert f" on {BRANCH}" in second.message
    two = _head(central, env, BRANCH)
    assert two != one
    assert "Two." in git(
        "show", f"{two}:projects/{PROJECT_SLUG}/steering/note.md", cwd=central, env=env
    )
    assert {b for b in _branches(central, env) if b.startswith("kiro-config/")} == {BRANCH}

    again = sync.push(stable, workspace_root=project, env=env)
    assert again.status == "already-proposed"
    assert again.branch == BRANCH
    assert again.message == "your open proposal already holds this content"
    assert _head(central, env, BRANCH) == two  # nothing pushed


def test_a_dry_run_names_the_stable_branch(
    stable: Config, env: dict[str, str], project: Path, central: Path
) -> None:
    _note(project, "One.")
    dry = sync.push(stable, workspace_root=project, env=env, dry_run=True)
    assert dry.status == "dry-run"
    assert dry.branch == BRANCH
    assert not gitops.remote_branch_exists(stable, str(central), BRANCH, env=env)


def test_branches_of_older_versions_are_replaced(
    stable: Config, env: dict[str, str], project: Path, central: Path
) -> None:
    for name in (LEGACY, THEIRS, f"kiro-config/{PROJECT_SLUG}/someoneelse-0a1b2c3d"):
        git("branch", name, "main", cwd=central, env=env)
    _note(project, "One.")
    pushed = sync.push(stable, workspace_root=project, env=env)
    assert pushed.status == "pushed"
    assert pushed.superseded == (LEGACY,)
    assert "replaced 1 earlier proposal of yours (without GITLAB_TOKEN, steersync cannot close" in (
        pushed.message
    )
    assert LEGACY not in _branches(central, env)
    assert THEIRS in _branches(central, env)

    # An identical push still clears an older branch that reappeared.
    git("branch", LEGACY, "main", cwd=central, env=env)
    again = sync.push(stable, workspace_root=project, env=env)
    assert again.status == "already-proposed"
    assert again.superseded == (LEGACY,)
    assert LEGACY not in _branches(central, env)


def test_the_push_never_overwrites_a_branch_that_moved(
    stable: Config, env: dict[str, str], project: Path, central: Path, tmp_path: Path
) -> None:
    _note(project, "One.")
    sync.push(stable, workspace_root=project, env=env)
    cache = tmp_path / "lease"
    git("clone", "-q", str(central), str(cache), cwd=tmp_path, env=env)
    git("checkout", "-q", "-b", BRANCH, f"origin/{BRANCH}", cwd=cache, env=env)
    git("commit", "-q", "--allow-empty", "-m", "local", cwd=cache, env=env)
    stale = "0" * 40
    with pytest.raises(GitError):
        gitops.push_branch(
            stable, cache, url=str(central), branch=BRANCH, push_options=(), env=env, lease=stale
        )
    current = _head(central, env, BRANCH)
    gitops.push_branch(
        stable, cache, url=str(central), branch=BRANCH, push_options=(), env=env, lease=current
    )
    assert _head(central, env, BRANCH) != current


def test_fleet_knows_what_this_machine_proposed(
    stable: Config, env: dict[str, str], project: Path, central: Path
) -> None:
    _note(project, "One.")
    pushed = sync.push(stable, workspace_root=project, env=env)
    assert pushed.digest is not None
    url = str(central)
    assert proposal_state.recorded_digest(env, url, BRANCH) == pushed.digest
    branches = (BRANCH, THEIRS)
    assert fleet._proposal(branches, stable, pushed.digest, url=url, env=env) == BRANCH
    assert fleet._proposal(branches, stable, "f" * 64, url=url, env=env) is None
    assert fleet._proposal((THEIRS,), stable, pushed.digest, url=url, env=env) is None


def test_proposal_state_survives_a_damaged_file(env: dict[str, str]) -> None:
    path = proposal_state.state_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[not a mapping]", encoding="utf-8")
    assert proposal_state.recorded_digest(env, "u", "b") is None
    path.write_text("{broken", encoding="utf-8")
    assert proposal_state.recorded_digest(env, "u", "b") is None
    proposal_state.record(env, "https://jdoe:secret@gitlab.example.com/acme/kiro.git", "b", "d1")
    assert "secret" not in path.read_text(encoding="utf-8")
    assert (
        proposal_state.recorded_digest(
            env, "https://jdoe:secret@gitlab.example.com/acme/kiro.git", "b"
        )
        == "d1"
    )


def test_a_failed_record_is_only_a_warning(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(*args: object, **kwargs: object) -> tuple[int, str]:
        raise OSError("read-only file system")

    monkeypatch.setattr("steersync.proposal_state.tempfile.mkstemp", refuse)
    proposal_state.record(env, "u", "b", "d")
    assert "could not record the proposal" in caplog.text


@pytest.mark.parametrize(
    ("template", "stable_", "valid"),
    [
        ("kiro-config/{project}/{user}", True, True),
        ("kiro-config/{project}/{user}-{hash}", False, True),
        ("kiro-config/{project}/{hash}", False, True),
        ("kiro-config/{project}/shared", True, False),  # everybody on one branch
    ],
)
def test_branch_templates(template: str, stable_: bool, valid: bool) -> None:
    if not valid:
        with pytest.raises(ValueError, match="must contain"):
            Config.model_validate({"branch": {"template": template}})
        return
    config = Config.model_validate({"branch": {"template": template}})
    assert config.branch.stable is stable_


def test_own_earlier_finds_the_hashed_branches_of_older_versions() -> None:
    config = Config()
    found = sync.own_earlier(
        config,
        "team/app",
        "jdoe",
        [
            "kiro-config/team/app/jdoe",
            "kiro-config/team/app/jdoe-3580d539",
            "kiro-config/team/app/jdoes-3580d539",
            "kiro-config/team/app/rroe-3580d539",
        ],
        "kiro-config/team/app/jdoe",
    )
    assert found == ("kiro-config/team/app/jdoe-3580d539",)
