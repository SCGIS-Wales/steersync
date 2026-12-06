"""Scope (R1) and layout allow list (R2) of the CI gate."""

import pytest

from steersync.ci.layout import ROOT_FILES, check_layout, check_scope, classify_path
from steersync.ci.model import EXIT_SCOPE, Change, ChangeStatus, Proposal, exit_code_of
from steersync.config import CollectionConfig, Config, load_config


@pytest.fixture
def config(env: dict[str, str]) -> Config:
    return load_config(env=env)


def _with_collection(config: Config, name: str, collection: CollectionConfig) -> Config:
    return config.model_copy(update={"collections": {**config.collections, name: collection}})


def _change(path: str, status: ChangeStatus = "M") -> Change:
    mode = "000000" if status == "D" else "100644"
    return Change(path, status, "100644", mode, "0" * 40)


APP = Proposal("kiro-config/acme/app/jdoe-1234abcd", "project", "acme/app", "jdoe", "1234abcd")
GLOBAL = Proposal("kiro-config/global/jdoe", "global", None, "jdoe", None)


# --- R1 scope -------------------------------------------------------------------------


def test_scope_accepts_own_project_folder(config: Config) -> None:
    changes = [
        _change("projects/acme/app/steering/product.md"),
        _change("projects/acme/app/skills/x/SKILL.md", "D"),
    ]
    assert check_scope(changes, APP, config) == []


def test_proposal_touching_another_project_exits_20(config: Config) -> None:
    changes = [
        _change("projects/acme/app/steering/product.md"),
        _change("projects/acme/other/steering/product.md"),
        _change("global/steering/rules.md"),
    ]
    findings = check_scope(changes, APP, config)
    assert [f.path for f in findings] == [
        "projects/acme/other/steering/product.md",
        "global/steering/rules.md",
    ]
    assert all(f.check == "scope" and f.level == "error" for f in findings)
    assert exit_code_of(findings) == EXIT_SCOPE == 20
    assert "projects/acme/app/" in findings[0].message


def test_scope_rejects_a_nested_project_sharing_the_prefix(config: Config) -> None:
    findings = check_scope([_change("projects/acme/app/sub/steering/x.md")], APP, config)
    assert [f.path for f in findings] == ["projects/acme/app/sub/steering/x.md"]


def test_scope_rejects_a_sibling_with_the_same_prefix(config: Config) -> None:
    findings = check_scope([_change("projects/acme/app2/steering/x.md")], APP, config)
    assert len(findings) == 1


def test_global_proposal_stays_under_global(config: Config) -> None:
    changes = [_change("global/steering/rules.md"), _change("projects/acme/app/steering/a.md")]
    findings = check_scope(changes, GLOBAL, config)
    assert [f.path for f in findings] == ["projects/acme/app/steering/a.md"]
    assert "global proposal" in findings[0].message


def test_scope_rejects_root_files_in_a_proposal(config: Config) -> None:
    assert len(check_scope([_change("steersync-ci.yaml")], APP, config)) == 1


def test_no_proposal_no_scope_findings(config: Config) -> None:
    assert check_scope([_change("anything/at/all")], None, config) == []


# --- R2 layout ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "collection", "project"),
    [
        ("global/steering/rules.md", "steering", None),
        ("global/skills/release/SKILL.md", "skills", None),
        ("projects/acme/app/steering/product.md", "steering", "acme/app"),
        ("projects/acme/platform/api/specs/tls/tasks.md", "specs", "acme/platform/api"),
        ("projects/acme/app/settings/mcp.json", "settings", "acme/app"),
        ("projects/acme/app/kiroignore/.kiroignore", "kiroignore", "acme/app"),
        ("projects/acme/app/agents-md/sub/AGENTS.md", "agents-md", "acme/app"),
    ],
)
def test_kiro_content_is_allowed(
    config: Config, path: str, collection: str, project: str | None
) -> None:
    verdict = classify_path(path, config)
    assert verdict.allowed, verdict.reason
    assert verdict.collection == collection
    assert verdict.project == project
    assert verdict.scope == ("global" if project is None else "project")
    assert verdict.reason == ""


@pytest.mark.parametrize("name", sorted(ROOT_FILES))
def test_root_files_are_allowed(config: Config, name: str) -> None:
    verdict = classify_path(name, config)
    assert verdict.allowed
    assert verdict.scope == "root"


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("notes.txt", "outside global/ or projects/<project>/"),
        ("docs/README.md", "outside"),
        ("../etc/passwd", "safe relative path"),
        ("/etc/passwd", "safe relative path"),
        ("", "safe relative path"),
        ("global/random/file.md", "not in any collection directory"),
        ("projects/acme/app/random.md", "not in any collection directory"),
        ("global/steering/notes.txt", "'steering' does not include this file"),
        ("projects/acme/app/agents/run.sh", "'agents' does not include"),
        ("projects/acme/app/specs/x/__pycache__/a.pyc", "'specs' does not include"),
        ("global/specs/x/tasks.md", "'specs' has no global scope"),
        ("projects/acme/app/steering", "is a collection directory"),
        ("projects/acme/app/steering/.hidden/a.md", "hidden directories"),
        ("projects/acme/app/skills/x/.env", "hidden file"),
        ("global/knowledge/note.md", "'knowledge' is disabled"),
    ],
)
def test_other_paths_are_denied(config: Config, path: str, reason: str) -> None:
    verdict = classify_path(path, config)
    assert not verdict.allowed
    assert reason in verdict.reason


def test_denied_path_names_the_nearest_collection(config: Config) -> None:
    verdict = classify_path("projects/acme/app/steering/image.png", config)
    assert verdict.collection == "steering"
    assert verdict.project == "acme/app"


def test_collection_without_project_scope(config: Config) -> None:
    only_global = CollectionConfig(global_path="extras", central_dir="extras")
    cfg = _with_collection(config, "extras", only_global)
    assert classify_path("global/extras/a.md", cfg).allowed
    assert "no project scope" in classify_path("projects/acme/app/extras/a.md", cfg).reason


def test_max_depth_and_nested_central_dir(config: Config) -> None:
    shallow = CollectionConfig(
        workspace_path=".kiro/deep", global_path="deep", central_dir="kiro/deep", max_depth=1
    )
    cfg = _with_collection(config, "deep", shallow)
    assert classify_path("global/kiro/deep/a.md", cfg).allowed
    assert "1 directory level" in classify_path("global/kiro/deep/x/a.md", cfg).reason


def test_check_layout_reports_only_denied_paths(config: Config) -> None:
    findings = check_layout(
        ["README.md", "global/steering/a.md", "projects/acme/app/steering/x.png", "junk.bin"],
        config,
    )
    assert [f.path for f in findings] == ["projects/acme/app/steering/x.png", "junk.bin"]
    assert all(f.check == "layout" and f.exit_code == EXIT_SCOPE for f in findings)
    assert "'steering'" in findings[0].message
    assert exit_code_of(findings) == 20


def test_configurable_directory_names(config: Config) -> None:
    remote = config.remote.model_copy(update={"global_dir": "shared", "projects_dir": "repos"})
    cfg = config.model_copy(update={"remote": remote})
    assert classify_path("shared/steering/a.md", cfg).allowed
    assert classify_path("repos/acme/app/steering/a.md", cfg).allowed
    assert not classify_path("global/steering/a.md", cfg).allowed
    scope = Proposal("b", "project", "acme/app", "jdoe", None)
    assert check_scope([_change("repos/acme/app/steering/a.md")], scope, cfg) == []
