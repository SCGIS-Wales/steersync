"""The time budget: the worst case of a push and a configuration that fits a limit."""

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from steersync import budget
from steersync.config import Config


def test_fit_lands_inside_the_budget() -> None:
    assert budget.worst_case_seconds(Config()) > 150
    fitted = budget.fit(Config(), 150)
    assert budget.worst_case_seconds(fitted) <= 150
    assert fitted.git.timeout_seconds >= 5


def test_retries_go_before_the_git_timeout() -> None:
    fitted = budget.fit(Config(), 150)
    assert fitted.git.retries == 0
    assert fitted.gitlab.retries == 0
    # Two git calls and one GitLab call of 30 s: 60 s each is what fits.
    assert fitted.git.timeout_seconds == 60
    assert fitted.gitlab.timeout_seconds == 30


def test_a_configuration_that_fits_is_unchanged() -> None:
    config = Config()
    assert budget.fit(config, budget.worst_case_seconds(config)) == config


def test_a_tiny_budget_ends_at_the_minimum_timeouts() -> None:
    fitted = budget.fit(Config(), 1)
    assert fitted.git.timeout_seconds == budget.MIN_TIMEOUT_SECONDS
    assert fitted.gitlab.timeout_seconds == budget.MIN_TIMEOUT_SECONDS
    assert fitted.git.retries == fitted.gitlab.retries == 0


@given(st.integers(min_value=40, max_value=2000))
def test_fit_never_exceeds_a_reachable_budget(seconds: int) -> None:
    fitted = budget.fit(Config(), seconds)
    assert budget.worst_case_seconds(fitted) <= seconds
    assert fitted.git.timeout_seconds <= Config().git.timeout_seconds


def test_budget_must_be_below_the_request_timeout() -> None:
    with pytest.raises(ValidationError):
        Config.model_validate({"mcp": {"tool_budget_seconds": 200, "request_timeout_ms": 180000}})
    with pytest.raises(ValidationError, match="request_timeout_ms"):
        Config.model_validate({"mcp": {"tool_budget_seconds": 175, "request_timeout_ms": 180000}})
    assert Config.model_validate({"mcp": {"tool_budget_seconds": 170}}).mcp.request_timeout_ms


def test_update_index_must_be_https() -> None:
    with pytest.raises(ValidationError, match="https"):
        Config.model_validate({"update": {"index_url": "http://pypi.example.com/steersync"}})
