"""The GitLab pipeline in ``tests/ci/fixtures/gitlab-ci.yml`` (and docs/ci-gate.md) parses,
and every ``steersync ci`` command and option it uses exists with that name."""

import re
import shlex
from pathlib import Path
from typing import Any

import click
import pytest
import yaml

from steersync.ci.cli import ci
from steersync.errors import GitError, GitLabError

FIXTURE = Path(__file__).parent / "fixtures" / "gitlab-ci.yml"
DOC = Path(__file__).parents[2] / "docs" / "ci-gate.md"
KINDS = {"mr", "main", "housekeeping"}
KEYWORDS = {"workflow", "variables", "default", "stages"}


@pytest.fixture(scope="module")
def pipeline() -> dict[str, Any]:
    loaded = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _jobs(pipeline: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {name: job for name, job in pipeline.items() if name not in KEYWORDS}


def test_workflow_sets_one_gate_kind_per_source(pipeline: dict[str, Any]) -> None:
    rules = pipeline["workflow"]["rules"]
    kinds = [rule.get("variables", {}).get("GATE_KIND") for rule in rules]
    assert set(kinds) - {None} == KINDS
    assert rules[-1] == {"when": "never"}  # no branch pipelines for proposal branches


def test_every_job_runs_for_one_kind_and_a_known_stage(pipeline: dict[str, Any]) -> None:
    stages = set(pipeline["stages"])
    jobs = _jobs(pipeline)
    assert set(jobs) == {
        "mr:check",
        "mr:report",
        "main:verify",
        "main:publish",
        "main:on-failure",
        "housekeeping",
    }
    for name, job in jobs.items():
        assert job["stage"] in stages, name
        (rule,) = job["rules"]
        kind = re.fullmatch(r'\$GATE_KIND == "(\w+)"', rule["if"])
        assert kind is not None, name
        assert kind.group(1) in KINDS, name
        assert "changes" not in rule, name  # a skipped job cannot fail
    assert jobs["mr:report"]["allow_failure"] is True
    assert jobs["main:on-failure"]["rules"][0]["when"] == "on_failure"


def test_retries_are_for_git_and_gitlab_trouble_only(pipeline: dict[str, Any]) -> None:
    assert pipeline["default"]["retry"]["exit_codes"] == [GitError.exit_code, GitLabError.exit_code]


def test_the_version_is_pinned(pipeline: dict[str, Any]) -> None:
    variables = pipeline["variables"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", variables["STEERSYNC_VERSION"])
    assert "steersync==${STEERSYNC_VERSION}" in variables["STEERSYNC"]


def _steersync_calls(pipeline: dict[str, Any]) -> list[list[str]]:
    return [
        shlex.split(line)[1:]
        for job in _jobs(pipeline).values()
        for line in job["script"]
        if line.startswith("$STEERSYNC ")
    ]


def _options(command: click.Command) -> set[str]:
    return {opt for param in command.params for opt in param.opts if opt.startswith("--")}


def test_every_steersync_call_uses_real_commands_and_options(pipeline: dict[str, Any]) -> None:
    calls = _steersync_calls(pipeline)
    used = {call[1] for call in calls}
    assert used == {"mr", "report", "main", "catalogue", "open-issue", "housekeeping"}
    for call in calls:
        assert call[0] == "ci"
        command = ci.get_command(click.Context(ci), call[1])
        assert command is not None, call
        given = {arg for arg in call[2:] if arg.startswith("--")}
        assert given <= _options(command), (call[1], given - _options(command))


def test_the_documented_pipeline_is_the_fixture() -> None:
    """docs/ci-gate.md shows the same file, so the two cannot drift apart."""
    text = DOC.read_text(encoding="utf-8")
    block = re.search(r"```yaml\n(# The Kiro gate pipeline.*?)```", text, re.DOTALL)
    assert block is not None
    assert block.group(1) == FIXTURE.read_text(encoding="utf-8")
