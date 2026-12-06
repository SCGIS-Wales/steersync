"""How long a push can take at worst, and a configuration that fits a time limit.

A push makes two git network calls (refresh the central copy, push the proposal) and
one GitLab API call (the merge request). Each runs up to its timeout once per attempt
and waits between attempts. A caller with a hard limit (Kiro's MCP request timeout, a
git hook) lowers retries and timeouts until the worst case fits, instead of being cut
off halfway through.
"""

from steersync.config import Config, GitConfig, GitLabConfig
from steersync.retry import RetryPolicy

# The fewest seconds a git or GitLab call may wait; below this nothing connects.
MIN_TIMEOUT_SECONDS = 5
# Git network calls in one push: refresh the central copy, push the proposal branch.
GIT_NETWORK_CALLS = 2


def _backoff_seconds(retries: int, base: float, cap: float) -> float:
    """The longest total wait between ``retries + 1`` attempts, jitter included."""
    jitter = RetryPolicy(retries + 1, base, cap).jitter
    return sum(min(base * float(1 << attempt), cap) * (1 + jitter) for attempt in range(retries))


def _git_call_seconds(git: GitConfig) -> float:
    backoff = _backoff_seconds(
        git.retries, git.retry_backoff_seconds, git.retry_max_backoff_seconds
    )
    return git.timeout_seconds * (git.retries + 1) + backoff


def _gitlab_seconds(gitlab: GitLabConfig) -> float:
    backoff = _backoff_seconds(
        gitlab.retries, gitlab.retry_backoff_seconds, gitlab.retry_max_backoff_seconds
    )
    return gitlab.timeout_seconds * (gitlab.retries + 1) + backoff


def worst_case_seconds(config: Config) -> float:
    """The longest a push can take with ``config``: every attempt times out."""
    return GIT_NETWORK_CALLS * _git_call_seconds(config.git) + _gitlab_seconds(config.gitlab)


def _with_git(config: Config, **update: int) -> Config:
    return config.model_copy(update={"git": config.git.model_copy(update=update)})


def _with_gitlab(config: Config, **update: int) -> Config:
    return config.model_copy(update={"gitlab": config.gitlab.model_copy(update=update)})


def _largest_timeout(current: int, attempts: int, available: float) -> int:
    """The largest timeout, between the minimum and ``current``, of which ``attempts`` fit."""
    return max(MIN_TIMEOUT_SECONDS, min(current, int(available // attempts)))


def fit(config: Config, seconds: float) -> Config:
    """``config`` with retries and timeouts lowered until a push takes at most ``seconds``.

    Retries go first, git's then GitLab's, because a retry that cannot finish in time is
    worth nothing; then the git timeout, then the GitLab timeout, never below five
    seconds. A configuration that already fits is returned unchanged.
    """
    fitted = config
    while worst_case_seconds(fitted) > seconds and fitted.git.retries > 0:
        fitted = _with_git(fitted, retries=fitted.git.retries - 1)
    while worst_case_seconds(fitted) > seconds and fitted.gitlab.retries > 0:
        fitted = _with_gitlab(fitted, retries=fitted.gitlab.retries - 1)
    if worst_case_seconds(fitted) > seconds:
        git = fitted.git
        backoff = _git_call_seconds(git) - git.timeout_seconds * (git.retries + 1)
        available = (seconds - _gitlab_seconds(fitted.gitlab)) / GIT_NETWORK_CALLS - backoff
        attempts = git.retries + 1
        fitted = _with_git(
            fitted, timeout_seconds=_largest_timeout(git.timeout_seconds, attempts, available)
        )
    if worst_case_seconds(fitted) > seconds:
        gitlab = fitted.gitlab
        available = seconds - GIT_NETWORK_CALLS * _git_call_seconds(fitted.git)
        fitted = _with_gitlab(
            fitted,
            timeout_seconds=_largest_timeout(gitlab.timeout_seconds, gitlab.retries + 1, available),
        )
    return fitted
