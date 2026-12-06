"""Exception types raised by steersync.

Each error carries a process exit code so the CLI can map failures consistently.
"""


class SteersyncError(Exception):
    """Base error for all steersync failures."""

    exit_code: int = 1


class ConfigError(SteersyncError):
    """Configuration is missing, malformed or fails validation."""

    exit_code = 2


class GitError(SteersyncError):
    """A git invocation failed or returned unexpected output."""

    exit_code = 3


class LintError(SteersyncError):
    """Steering documents failed validation."""

    exit_code = 4


class SyncConflictError(SteersyncError):
    """Local and remote steering changed in incompatible ways."""

    exit_code = 5


class UnsafePathError(SteersyncError):
    """A path escaped the directory it must stay inside."""

    exit_code = 6


class LimitExceededError(SteersyncError):
    """Content from the central repository exceeds the configured safety limits."""

    exit_code = 7


class LockTimeoutError(SteersyncError):
    """Another steersync process held the cache lock for too long."""

    exit_code = 8


class GitLabError(SteersyncError):
    """A GitLab API call failed or the token for it is missing."""

    exit_code = 9


class ClientTooOldError(SteersyncError):
    """The central repository needs a newer steersync than the one installed."""

    exit_code = 10
