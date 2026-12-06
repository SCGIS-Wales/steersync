"""Configuration loading and validation.

Configuration is layered: packaged defaults, then an optional YAML file, then
environment variables. Everything is validated with pydantic before use.
"""

import logging
import os
import re
from collections.abc import Mapping, Sequence
from importlib import resources
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from steersync.errors import ConfigError
from steersync.progress import Phase
from steersync.schema.frontmatter import FieldSpec

ENV_CONFIG = "STEERSYNC_CONFIG"
ENV_REMOTE = "STEERSYNC_REMOTE"
ENV_DEFAULT_BRANCH = "STEERSYNC_DEFAULT_BRANCH"
ENV_CACHE_DIR = "STEERSYNC_CACHE_DIR"
ENV_LOG_LEVEL = "STEERSYNC_LOG_LEVEL"
ENV_LOG_FORMAT = "STEERSYNC_LOG_FORMAT"
ENV_STRICT = "STEERSYNC_STRICT"
ENV_GIT_BINARY = "STEERSYNC_GIT_BINARY"
ENV_GITLAB_API_URL = "STEERSYNC_GITLAB_API_URL"
ENV_GITLAB_PROJECT = "STEERSYNC_GITLAB_PROJECT"

CONFIG_FILE_NAMES: tuple[str, ...] = ("steersync.yaml", "steersync.yml")

_WINDOWS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_SCP_LIKE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9.\-\[\]]+:(?![/\\]{2})[^\s]+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+$")
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
_ALLOWED_PLACEHOLDERS = frozenset({"default_branch", "project", "user", "hash", "title"})
_COLLECTION_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")

LintProfile = Literal[
    "steering",
    "markdown",
    "spec",
    "knowledge",
    "skill",
    "agent",
    "hooks",
    "settings",
    "prompt",
    "workflow",
    "kiroignore",
    "review",
    "json",
    "generic",
]
LINT_PROFILES: tuple[str, ...] = (
    "steering",
    "markdown",
    "spec",
    "knowledge",
    "skill",
    "agent",
    "hooks",
    "settings",
    "prompt",
    "workflow",
    "kiroignore",
    "review",
    "json",
    "generic",
)
# Deprecated ``paths`` keys and the collection setting that replaced each one.
_LEGACY_PATH_KEYS: dict[str, tuple[str, str]] = {
    "workspace_steering": ("steering", "workspace_path"),
    "global_steering": ("steering", "global_path"),
}

log = logging.getLogger(__name__)


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ForbiddenPattern(_Strict):
    """A regular expression that must not appear in a steering document."""

    id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")
    pattern: str = Field(min_length=1, max_length=512)
    message: str = Field(min_length=1, max_length=200)

    @field_validator("pattern")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            msg = f"invalid regular expression: {exc}"
            raise ValueError(msg) from exc
        return value


class PyMarkdownConfig(_Strict):
    enabled: bool = True
    severity: Literal["error", "warning"] = "warning"
    disabled_rules: tuple[str, ...] = ()


class PracticeLimitsConfig(_Strict):
    """Thresholds behind the best practice warnings (see docs/validation.md)."""

    always_file_bytes: int = Field(default=16_384, ge=1024)
    always_total_bytes: int = Field(default=49_152, ge=1024)
    auto_description_min_chars: int = Field(default=20, ge=1)
    skill_name_max_chars: int = Field(default=64, ge=1)
    skill_description_max_chars: int = Field(default=1024, ge=1)
    skill_body_max_lines: int = Field(default=500, ge=1)
    hook_timeout_max_seconds: int = Field(default=300, ge=1)
    prompt_name_max_chars: int = Field(default=50, ge=1)


_DEFAULT_METADATA_FIELDS: dict[str, dict[str, Any]] = {
    "owner": {"pattern": r"^@?[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)?$"},
    "tags": {"list": True, "separator": ","},
    "references": {"list": True, "separator": " ", "pattern": r"^(https://|#\[\[(file|folder):)"},
    "review-by": {"type": "date", "warn_when_past": True},
    "verified-on": {"type": "date"},
    "status": {"enum": ["draft", "active", "partial", "superseded", "deprecated"]},
    "version": {"pattern": r"^\d+\.\d+(\.\d+)?$"},
}


class FrontMatterConfig(_Strict):
    """Kiro native keys versus organisational metadata in steering and skill front matter."""

    # embedded: one `metadata` map in the front matter; sidecar: .kiro/steersync.meta.yaml.
    metadata_placement: Literal["embedded", "sidecar"] = "embedded"
    metadata_key: str = "metadata"
    allowed_extra_keys: tuple[str, ...] = ()
    metadata_fields: dict[str, FieldSpec] = Field(
        default_factory=lambda: {k: FieldSpec(**v) for k, v in _DEFAULT_METADATA_FIELDS.items()}
    )
    # Keys of the knowledge note schema: a steering file with these and no inclusion is a
    # knowledge note that would load on every turn (fm-knowledge-in-steering).
    knowledge_keys: tuple[str, ...] = ("title", "domain", "verified_on", "sources", "relations")
    sidecar: str = ".kiro/steersync.meta.yaml"


class BudgetsConfig(_Strict):
    """Context budgets: what loads on every turn, and skill size."""

    always_chars: int = Field(default=49_152, ge=1)
    skill_lines: int = Field(default=500, ge=1)
    skill_tokens: int = Field(default=5_000, ge=1)
    chars_per_token: int = Field(default=4, ge=1)
    # A bullet repeated in more than one steering file (steering-dup-rule) when it has at
    # least this many characters after normalising.
    dup_rule_min_chars: int = Field(default=24, ge=1)


class SpecConfig(_Strict):
    """spec-ears: acceptance criteria in EARS form (WHEN/IF/WHILE/WHERE ... SHALL)."""

    criteria_heading: str = r"(?i)^#+\s*acceptance criteria"
    ears_pattern: str = r"(?i)^(WHEN|IF|WHILE|WHERE|THE)\b.*\bSHALL\b"


FixSafety = Literal["safe", "unsafe", "never"]
_DEFAULT_FIX_SAFETY: dict[str, FixSafety] = {
    "file-bom": "safe",
    "file-eol": "safe",
    "fm-leading-blank": "safe",
    "fm-key-case": "safe",
    "fm-inclusion-case": "safe",
    "json-format": "safe",
    "fm-inclusion-typo": "unsafe",
    "fm-quote-glob": "unsafe",
    "fm-filematch-comma": "unsafe",
    "fm-auto-name": "unsafe",
    "fm-move-to-metadata": "unsafe",
    "skill-name-case": "unsafe",
    "md-final-newline": "safe",
    "md-trailing-space": "safe",
    "md-hard-tabs": "safe",
    "md-ul-style": "safe",
    "md-hr-style": "safe",
    "md-fence-style": "safe",
    "md-heading-space": "safe",
    "md-list-space": "safe",
    "md-quote-space": "safe",
    "md-list-indent": "safe",
    "md-blanks-around": "safe",
    "md-blanks-around-lists": "unsafe",
    "md-heading-increment": "unsafe",
    "md-ol-prefix": "unsafe",
    "md-code-style": "unsafe",
}


class FixConfig(_Strict):
    """steersync lint --fix: the fix catalogue's safety classes and the guards."""

    engine: Literal["pymarkdown", "builtin"] = "pymarkdown"
    safety: dict[str, FixSafety] = Field(default_factory=lambda: dict(_DEFAULT_FIX_SAFETY))
    extend_safe_fixes: tuple[str, ...] = ()
    extend_unsafe_fixes: tuple[str, ...] = ()
    unfixable: tuple[str, ...] = ()
    max_passes: int = Field(default=100, ge=1)
    require_clean_git: bool = True


class KnowledgeLintConfig(_Strict):
    """Knowledge notes are retrieved in chunks: keep the summary early and sections short."""

    summary_within_lines: int = Field(default=5, ge=1)
    frontmatter_chars: int = Field(default=600, ge=1)
    section_words: int = Field(default=250, ge=1)
    max_age_days: int = Field(default=90, ge=1)


class KiroLimitsConfig(_Strict):
    """Documented Kiro limits for file:// agent resources (Kiro CLI 3.1)."""

    agent_file_resources_max: int = Field(default=32, ge=1)
    agent_file_resources_chars: int = Field(default=100_000, ge=1)
    file_chars_truncate: int = Field(default=50_000, ge=1)
    file_bytes_skip: int = Field(default=1_048_576, ge=1)
    # Kiro reviewer reads REVIEW.md and REVIEW_RULES.yaml up to 128 KB each.
    review_file_bytes: int = Field(default=131_072, ge=1)


class ReviewRuleKeysConfig(_Strict):
    """Keys of REVIEW_RULES.yaml (README of kirodotdev/kiro-reviewer-action)."""

    top: tuple[str, ...] = ("default-rule", "custom-rules", "file-exclusions")
    default_rule: tuple[str, ...] = ("confidence-threshold",)
    custom_rule: tuple[str, ...] = ("id", "rule", "blocking", "file-patterns")
    file_exclusions: tuple[str, ...] = ("use-defaults", "exclude", "include")


# Top level keys of a Kiro V3 agent (IDE 1.x and CLI 3.x schema).
_V3_AGENT_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "prompt",
    "model",
    "tools",
    "excludedTools",
    "permissions",
    "resources",
    "mcpServers",
    "hooks",
    "includeMcpJson",
    "includePowers",
    "welcomeMessage",
)
# Keys `/upgrade-agent` (Kiro CLI 3.5) writes next to "permissions" in an upgraded agent:
# accepted there, legacy only in an agent that has no "permissions".
_UPGRADED_AGENT_KEYS: tuple[str, ...] = ("allowedTools", "toolsSettings", "kiroUpgrade")
# Keys V3 no longer reads, and what replaces each.
_LEGACY_AGENT_KEYS: dict[str, str] = {
    "allowedTools": "permissions",
    "toolsSettings": "permissions",
    "toolAliases": "tools and excludedTools",
    "keyboardShortcut": "nothing (removed in V3)",
}


_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
# The first Kiro CLI release that runs each hook trigger (Kiro hook types reference).
_HOOK_TRIGGER_MIN_CLI: dict[str, str] = {
    "PreCompact": "3.1.0",
    "PostCompact": "3.1.0",
    "PermissionRequest": "3.4.0",
    "SubagentStop": "3.6.0",
}


class LintConfig(_Strict):
    # Best practice warnings from the Kiro documentation. Never errors.
    practices: bool = True
    practice_limits: PracticeLimitsConfig = PracticeLimitsConfig()
    require_h1: bool = True
    file_reference_check: bool = True
    pymarkdown: PyMarkdownConfig = PyMarkdownConfig()
    forbidden_patterns: tuple[ForbiddenPattern, ...] = ()
    kiro_limits: KiroLimitsConfig = KiroLimitsConfig()
    frontmatter: FrontMatterConfig = FrontMatterConfig()
    budgets: BudgetsConfig = BudgetsConfig()
    spec: SpecConfig = SpecConfig()
    knowledge: KnowledgeLintConfig = KnowledgeLintConfig()
    # Findings at or above this severity make lint exit 4.
    fail_level: Literal["error", "warning", "info"] = "error"
    # Machines governed by a Kiro MCP registry run only mcp.json servers declared
    # {"type": "registry"}; report the others (mcp-registry-mode, info).
    mcp_registry_mode: bool = False
    fix: FixConfig = FixConfig()
    agent_fields: tuple[str, ...] = _V3_AGENT_FIELDS
    legacy_agent_keys: dict[str, str] = Field(default_factory=lambda: dict(_LEGACY_AGENT_KEYS))
    upgraded_agent_keys: tuple[str, ...] = _UPGRADED_AGENT_KEYS
    review_rule_keys: ReviewRuleKeysConfig = ReviewRuleKeysConfig()
    # The first Kiro CLI that runs each hook trigger (hook-min-version).
    hook_trigger_min_cli: dict[str, str] = Field(
        default_factory=lambda: dict(_HOOK_TRIGGER_MIN_CLI)
    )

    @field_validator("hook_trigger_min_cli")
    @classmethod
    def _trigger_versions(cls, value: dict[str, str]) -> dict[str, str]:
        for trigger, version in value.items():
            if not _VERSION_RE.match(version):
                msg = f"hook_trigger_min_cli.{trigger}: a version is MAJOR.MINOR.PATCH"
                raise ValueError(msg)
        return value


class KiroConfig(_Strict):
    """The oldest Kiro releases steersync supports (the V3 harness and its schema)."""

    min_cli_version: str = "3.1.0"
    min_ide_version: str = "1.4.86"
    # The newest Kiro CLI release this steersync release was checked against.
    verified_cli_version: str = "3.8.1"

    @field_validator("min_cli_version", "min_ide_version", "verified_cli_version")
    @classmethod
    def _version(cls, value: str) -> str:
        if not _VERSION_RE.match(value):
            msg = "a version is MAJOR.MINOR.PATCH, for example 3.1.0"
            raise ValueError(msg)
        return value


class RemoteConfig(_Strict):
    url: str = ""
    default_branch: str = Field(default="main", min_length=1, max_length=200)
    global_dir: str = Field(default="global", min_length=1)
    projects_dir: str = Field(default="projects", min_length=1)
    allowed_hosts: tuple[str, ...] = ()
    allow_local: bool = False
    push_options: tuple[str, ...] = ()

    @field_validator("global_dir", "projects_dir")
    @classmethod
    def _relative_dir(cls, value: str) -> str:
        if _escapes(value) or not PurePosixPath(value).parts:
            msg = "must be a relative directory inside the repository"
            raise ValueError(msg)
        return value.strip("/")

    @field_validator("push_options")
    @classmethod
    def _push_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for option in value:
            if "\n" in option or "\r" in option or not option.strip():
                msg = "push options must be single non empty lines"
                raise ValueError(msg)
            unknown = set(_PLACEHOLDER_RE.findall(option)) - _ALLOWED_PLACEHOLDERS
            if unknown:
                msg = f"unknown placeholder(s) in push option: {sorted(unknown)}"
                raise ValueError(msg)
        return value

    @field_validator("allowed_hosts")
    @classmethod
    def _hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for host in value:
            if not _HOST_RE.match(host):
                msg = f"invalid host name: {host!r}"
                raise ValueError(msg)
        return tuple(h.lower() for h in value)


class GitConfig(_Strict):
    binary: str = Field(default="git", min_length=1)
    timeout_seconds: int = Field(default=120, ge=5, le=3600)
    clone_depth: int = Field(default=1, ge=1, le=1000)
    retries: int = Field(default=2, ge=0, le=10)
    retry_backoff_seconds: float = Field(default=2.0, ge=0, le=60)
    retry_max_backoff_seconds: float = Field(default=30.0, ge=0, le=600)
    # Authenticate git over HTTPS with the token in gitlab.token_env, sent as an HTTP
    # header to the central host only (through the environment, never the command line).
    https_token_auth: bool = False
    # Time limit of the git ls-remote that steersync doctor runs against the central host.
    probe_timeout_seconds: int = Field(default=15, ge=1, le=300)

    @field_validator("binary")
    @classmethod
    def _binary(cls, value: str) -> str:
        if value.startswith("-") or any(c in value for c in "\n\r\0"):
            msg = "invalid git binary"
            raise ValueError(msg)
        return value


UserSource = Literal["os", "email", "name"]


class BranchConfig(_Strict):
    # Placeholders: {project} (the project slug), {user}, {hash}. The template must
    # start with a fixed prefix followed by {project} so proposals for one project
    # can be found with a glob. Without {hash} (the default) each user has one branch,
    # and so one merge request, per project: every push updates it. With {hash} each
    # new content gets its own branch.
    template: str = Field(default="kiro-config/{project}/{user}", min_length=1)
    hash_length: int = Field(default=8, ge=6, le=64)
    # Where {user} comes from, first match wins: the operating system user name
    # (letters and digits only), the local part of the git user.email, or the git
    # user.name. Everything is lowercased and reduced to letters, digits and dashes.
    user_from: tuple[UserSource, ...] = ("os", "email", "name")
    # Warn when another proposal branch for the same project is still on the remote.
    warn_existing: bool = True
    # After a successful push, delete your own earlier proposal branches for the same
    # project (and close their merge requests when a GitLab token is set).
    supersede_own: bool = True

    @field_validator("template")
    @classmethod
    def _template(cls, value: str) -> str:
        names = set(_PLACEHOLDER_RE.findall(value))
        unknown = names - {"project", "user", "hash"}
        if unknown:
            msg = f"unknown placeholder(s) in branch template: {sorted(unknown)}"
            raise ValueError(msg)
        if "{user}" not in value and "{hash}" not in value:
            msg = "branch template must contain {user} (or {hash}) so proposals do not collide"
            raise ValueError(msg)
        if "{project}" not in value:
            msg = "branch template must contain {project} so proposals are per repository"
            raise ValueError(msg)
        return value

    @field_validator("user_from")
    @classmethod
    def _user_from(cls, value: tuple[UserSource, ...]) -> tuple[UserSource, ...]:
        if not value:
            msg = "user_from must list at least one source"
            raise ValueError(msg)
        return value

    @property
    def stable(self) -> bool:
        """One branch per project and user, updated by every push (no ``{hash}``)."""
        return "{hash}" not in self.template

    def project_glob(self, project: str) -> str:
        """Return the glob matching every proposal branch of ``project``."""
        head = self.template.split("{user}", 1)[0]
        return head.format(project=project) + "*"


def _escapes(value: str) -> bool:
    """True for a path that is absolute or climbs out, by POSIX or Windows rules.

    Checked under both rules on every platform, so ``/abs`` is refused on Windows and
    ``C:\\abs`` on Linux: a configuration file is shared between machines.
    """
    posix, windows = PurePosixPath(value), PureWindowsPath(value)
    return (
        posix.is_absolute()
        or bool(windows.drive)
        or windows.root != ""
        or ".." in posix.parts
        or ".." in windows.parts
    )


def _relative_path(value: str) -> str:
    """Validate a path that must stay inside its base directory."""
    if _escapes(value) or not value.strip():
        msg = "must be a relative path without parent references"
        raise ValueError(msg)
    return value.strip().strip("/")


class CollectionConfig(_Strict):
    """One kind of Kiro content that is synced as a unit.

    A collection maps a directory in the workspace (and optionally one under the
    Kiro home) onto a directory in the central repository, and says which files
    inside it are synced and how they are validated.
    """

    enabled: bool = True
    description: str = Field(default="", max_length=200)
    # Directory relative to the workspace root; ``null`` means the collection has no
    # workspace scope (it is only synced globally).
    workspace_path: str | None = None
    # Directory relative to the Kiro home (``KIRO_HOME`` or ``~/.kiro``); ``null`` means
    # the collection has no global scope.
    global_path: str | None = None
    # Directory under ``global/`` and ``projects/<slug>/`` in the central repository.
    # Defaults to the collection name.
    central_dir: str | None = None
    # Glob patterns relative to the collection directory. ``**`` spans directories.
    include: tuple[str, ...] = ("**/*",)
    exclude: tuple[str, ...] = ()
    # Limit discovery to this many directory levels (1 = only the top level).
    max_depth: int | None = Field(default=None, ge=1, le=64)
    lint: LintProfile = "generic"
    # Add the workspace directory to ``.git/info/exclude`` on ``steersync init``.
    git_exclude: bool = True

    @field_validator("workspace_path", "global_path", "central_dir")
    @classmethod
    def _relative(cls, value: str | None) -> str | None:
        return None if value is None else _relative_path(value)

    @field_validator("include", "exclude")
    @classmethod
    def _patterns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            if not pattern.strip() or pattern.startswith(("/", "\\")) or "\\" in pattern:
                msg = f"invalid glob pattern {pattern!r}: patterns are relative posix globs"
                raise ValueError(msg)
            if ".." in PurePosixPath(pattern).parts or "\0" in pattern:
                msg = f"invalid glob pattern {pattern!r}: parent references are not allowed"
                raise ValueError(msg)
        return value

    @field_validator("include")
    @classmethod
    def _not_empty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            msg = "include must list at least one glob pattern"
            raise ValueError(msg)
        return value

    def literal_file_names(self) -> frozenset[str] | None:
        """File names every include pattern ends in, or ``None`` when any is a wildcard.

        Two collections may share a directory only when both select files by literal
        name and the names do not overlap, because each one plans, prunes and locks
        only the files its own patterns select.
        """
        names: set[str] = set()
        for pattern in self.include:
            name = PurePosixPath(pattern).name
            if any(c in name for c in "*?["):
                return None
            names.add(name)
        return frozenset(names)


def _shares_safely(left: CollectionConfig, right: CollectionConfig) -> bool:
    left_names, right_names = left.literal_file_names(), right.literal_file_names()
    return left_names is not None and right_names is not None and not left_names & right_names


class PathsConfig(_Strict):
    # The workspace record lives under the git directory (<git dir>/steersync/lock.json).
    global_lock: str = "steersync.lock.json"
    cache_dir: str = "~/.cache/steersync"

    @field_validator("global_lock")
    @classmethod
    def _relative(cls, value: str) -> str:
        return _relative_path(value)


class SyncConfig(_Strict):
    prune: bool = True
    strict_pull: bool = False
    # When the central repository cannot be reached and a cache clone exists, pull
    # from the cached copy of the default branch and warn instead of failing.
    offline_fallback: bool = True
    lock_timeout_seconds: int = Field(default=120, ge=1, le=3600)
    max_files: int = Field(default=1000, ge=1, le=100_000)
    max_total_bytes: int = Field(default=10_485_760, ge=1024, le=1_073_741_824)


class GitLabConfig(_Strict):
    """Merge request automation through the GitLab REST API (optional)."""

    # Name of the environment variable holding a GitLab token with the api scope.
    token_env: str = Field(default="GITLAB_TOKEN", min_length=1, pattern=r"^[A-Z][A-Z0-9_]*$")
    # Base URL of the API, e.g. https://gitlab.example.com/api/v4. Empty derives it
    # from the host of remote.url.
    api_url: str = ""
    # Project path of the central repository, e.g. platform/kiro-config. Empty
    # derives it from remote.url.
    project: str = ""
    # Branch merge requests target. Empty uses remote.default_branch.
    target_branch: str = ""
    # Create a merge request through the API after a successful push when the
    # token is available and no open merge request exists for the branch.
    auto_merge_request: bool = True
    remove_source_branch: bool = True
    squash: bool = False
    labels: tuple[str, ...] = ("kiro-config",)
    timeout_seconds: int = Field(default=30, ge=5, le=300)
    # Retries for transient API failures (502, 503, 504, 429, timeouts, resets). A create
    # merge request call is never repeated blindly: it first looks for the merge request.
    retries: int = Field(default=3, ge=0, le=10)
    retry_statuses: tuple[int, ...] = (429, 502, 503, 504)
    retry_backoff_seconds: float = Field(default=1.0, ge=0, le=60)
    retry_max_backoff_seconds: float = Field(default=30.0, ge=0, le=600)
    # GitLab can answer 404 for a branch or merge request for a moment after a push.
    retry_not_found: bool = True

    @field_validator("api_url")
    @classmethod
    def _api_url(cls, value: str) -> str:
        candidate = value.strip().rstrip("/")
        if candidate and not candidate.startswith("https://"):
            msg = "gitlab.api_url must start with https://"
            raise ValueError(msg)
        return candidate

    @field_validator("project")
    @classmethod
    def _project(cls, value: str) -> str:
        candidate = value.strip().strip("/")
        if candidate and (".." in candidate.split("/") or any(c in candidate for c in " \t\n")):
            msg = "gitlab.project must be a group/project path"
            raise ValueError(msg)
        return candidate


class SetupConfig(_Strict):
    """Selections setup remembers; written by setup itself, never secrets."""

    # The step ids accepted on the last run, preselected next time (ux.remember_selection).
    last: tuple[str, ...] = ()
    # Named selections: `steersync setup --profile NAME` loads one, or saves the accepted
    # selection under NAME when it does not exist yet.
    profiles: dict[str, tuple[str, ...]] = {}


class UxConfig(_Strict):
    """How commands that change state ask for approval."""

    # Ask "Apply?" again after the checkbox; enter on the checkbox is the approval.
    confirm_after_select: bool = False
    # Save the last accepted selection under setup.last in the user configuration.
    remember_selection: bool = True
    # End every run that writes with "Undo with: steersync restore <backup id>".
    show_undo_hint: bool = True


class FleetConfig(_Strict):
    """`steersync fleet`: every initialised repository on this machine."""

    scan_max_depth: int = Field(default=4, ge=1, le=12)
    # 0 picks min(8, number of CPUs).
    max_workers: int = Field(default=0, ge=0, le=64)
    # A central cache younger than this is shown without a network refresh.
    refresh_max_age_seconds: int = Field(default=300, ge=0, le=86_400)
    backup_keep_days: int = Field(default=14, ge=1, le=3650)
    backup_max_bytes: int = Field(default=536_870_912, ge=1_048_576)
    # The ~/.kiro (global) row in status, push and pull: off unless asked for, per run with
    # --global or always here.
    include_global: bool = False


PUSH_PHASES: tuple[Phase, ...] = ("lint", "refresh", "commit", "transfer", "merge-request")
PULL_PHASES: tuple[Phase, ...] = ("refresh", "apply")
_Seconds = Annotated[float, Field(gt=0, le=86_400)]
_Weight = Annotated[float, Field(gt=0, le=1000)]


def _in_phase_order(
    weights: dict[Phase, float], phases: tuple[Phase, ...], action: str
) -> dict[Phase, float]:
    unknown = [name for name in weights if name not in phases]
    if unknown:
        msg = f"ui.progress.weights.{action} has no phase {', '.join(unknown)}"
        raise ValueError(msg)
    return {phase: weights[phase] for phase in phases if phase in weights}


class ProgressWeights(_Strict):
    """How much of a run each phase is; the key order is the order the phases run in."""

    push: dict[Phase, _Weight] = {
        "lint": 5,
        "refresh": 15,
        "commit": 5,
        "transfer": 55,
        "merge-request": 20,
    }
    pull: dict[Phase, _Weight] = {"refresh": 60, "apply": 40}

    @field_validator("push")
    @classmethod
    def _push(cls, value: dict[Phase, float]) -> dict[Phase, float]:
        return _in_phase_order(value, PUSH_PHASES, "push")

    @field_validator("pull")
    @classmethod
    def _pull(cls, value: dict[Phase, float]) -> dict[Phase, float]:
        return _in_phase_order(value, PULL_PHASES, "pull")


class UiProgressConfig(_Strict):
    """Progress bars of push and pull."""

    # Learn the expected duration of each phase per remote host (a moving average).
    learn: bool = True
    weights: ProgressWeights = ProgressWeights()
    # A phase that git does not measure moves by time against these, up to 90 percent.
    expected_seconds: dict[Phase, _Seconds] = {
        "lint": 1,
        "refresh": 3,
        "commit": 1,
        "transfer": 5,
        "merge-request": 2,
        "apply": 1,
    }


class UiConfig(_Strict):
    """The terminal interface."""

    # auto: the full screen application on a terminal, the plain table otherwise.
    mode: Literal["auto", "tui", "plain"] = "auto"
    theme: str = Field(default="textual-dark", min_length=1, max_length=64)
    progress: UiProgressConfig = UiProgressConfig()


class HookConfig(_Strict):
    strict: bool = False
    timeout_seconds: int = Field(default=60, ge=5, le=3600)
    # The Kiro session hook prints at most this much (Kiro CLI 3.6 passes only the start
    # of longer hook output to the agent).
    max_output_chars: int = Field(default=3000, ge=200, le=100_000)


# Seconds between the end of a tool's budget and the moment the MCP server gives up on it:
# time for the cut off work to stop and the error to reach Kiro inside its request timeout.
MCP_GRACE_SECONDS = 10


class McpConfig(_Strict):
    """The MCP server and its entry in Kiro's mcp.json."""

    # "timeout" in the rendered mcp.json entry: how long Kiro waits for the server to start.
    startup_timeout_ms: int = Field(default=60_000, ge=1_000, le=600_000)
    # "requestTimeout" in the rendered entry: how long Kiro waits for one tool call.
    request_timeout_ms: int = Field(default=180_000, ge=20_000, le=3_600_000)
    # Each tool finishes or fails inside this many seconds; git and GitLab retries and
    # timeouts are lowered to fit.
    tool_budget_seconds: int = Field(default=150, ge=10, le=3_000)
    # How long setup waits while uvx downloads the pinned server once (step mcp.warm).
    warm_timeout_seconds: int = Field(default=300, ge=10, le=3_600)

    @model_validator(mode="after")
    def _budget_below_request_timeout(self) -> Self:
        if (self.tool_budget_seconds + MCP_GRACE_SECONDS) * 1000 > self.request_timeout_ms:
            msg = (
                f"mcp.tool_budget_seconds ({self.tool_budget_seconds}) plus "
                f"{MCP_GRACE_SECONDS} s must stay inside mcp.request_timeout_ms "
                f"({self.request_timeout_ms}), or Kiro gives up before steersync reports"
            )
            raise ValueError(msg)
        return self


class UpdateConfig(_Strict):
    """`steersync doctor --check-update`: the only request made to the package index."""

    index_url: str = Field(default="https://pypi.org/pypi/steersync/json", min_length=9)
    timeout_seconds: float = Field(default=3.0, gt=0, le=60)

    @field_validator("index_url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        if not value.startswith("https://"):
            msg = "update.index_url must be an https:// URL"
            raise ValueError(msg)
        return value


class LoggingConfig(_Strict):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    format: Literal["text", "json"] = "text"


class Config(_Strict):
    """Fully validated steersync configuration."""

    remote: RemoteConfig = RemoteConfig()
    git: GitConfig = GitConfig()
    branch: BranchConfig = BranchConfig()
    paths: PathsConfig = PathsConfig()
    collections: dict[str, CollectionConfig] = {}
    sync: SyncConfig = SyncConfig()
    gitlab: GitLabConfig = GitLabConfig()
    fleet: FleetConfig = FleetConfig()
    lint: LintConfig = LintConfig()
    kiro: KiroConfig = KiroConfig()
    ux: UxConfig = UxConfig()
    ui: UiConfig = UiConfig()
    setup: SetupConfig = SetupConfig()
    hook: HookConfig = HookConfig()
    mcp: McpConfig = McpConfig()
    update: UpdateConfig = UpdateConfig()
    logging: LoggingConfig = LoggingConfig()
    source_file: Path | None = None

    @field_validator("collections", mode="before")
    @classmethod
    def _default_central_dir(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        filled: dict[str, Any] = {}
        for name, raw in value.items():
            needs_default = isinstance(raw, dict) and raw.get("central_dir") is None
            filled[name] = {**raw, "central_dir": name} if needs_default else raw
        return filled

    @field_validator("collections")
    @classmethod
    def _collections(cls, value: dict[str, CollectionConfig]) -> dict[str, CollectionConfig]:
        seen: dict[str, dict[str, list[str]]] = {
            "central_dir": {},
            "workspace_path": {},
            "global_path": {},
        }
        for name, collection in value.items():
            if not _COLLECTION_NAME_RE.match(name):
                msg = f"invalid collection name {name!r}: use lowercase letters, digits and dashes"
                raise ValueError(msg)
            if collection.workspace_path is None and collection.global_path is None:
                msg = f"collection {name!r} needs a workspace_path or a global_path"
                raise ValueError(msg)
            if not collection.enabled:
                continue
            for key, used in seen.items():
                path = getattr(collection, key)
                if path is None:
                    continue
                for other in used.get(path, []):
                    if key == "central_dir" or not _shares_safely(value[other], collection):
                        msg = f"collections {other!r} and {name!r} share the same {key} {path!r}"
                        raise ValueError(msg)
                used.setdefault(path, []).append(name)
        return value

    def enabled_collections(self) -> dict[str, CollectionConfig]:
        """Return the enabled collections in configuration order."""
        return {name: c for name, c in self.collections.items() if c.enabled}

    def select_collections(self, names: Sequence[str] | None) -> dict[str, CollectionConfig]:
        """Return the enabled collections named in ``names`` (all of them when empty)."""
        enabled = self.enabled_collections()
        if not names:
            return enabled
        unknown = [n for n in names if n not in self.collections]
        if unknown:
            msg = f"unknown collection(s): {', '.join(sorted(unknown))}"
            raise ConfigError(msg)
        disabled = [n for n in names if n not in enabled]
        if disabled:
            msg = f"collection(s) disabled in configuration: {', '.join(sorted(disabled))}"
            raise ConfigError(msg)
        return {name: enabled[name] for name in dict.fromkeys(names)}


# Editors with the YAML language server validate and complete configuration files that
# start with this line; the schema is committed at schemas/config.schema.json.
CONFIG_SCHEMA_URL = (
    "https://raw.githubusercontent.com/SCGIS-Wales/steersync/main/schemas/config.schema.json"
)
CONFIG_SCHEMA_HEADER = f"# yaml-language-server: $schema={CONFIG_SCHEMA_URL}\n"


def default_config_text() -> str:
    """Return the packaged default configuration as YAML text, with the schema header."""
    packaged = resources.files("steersync.resources").joinpath("default_config.yaml")
    return CONFIG_SCHEMA_HEADER + packaged.read_text("utf-8")


def config_json_schema() -> dict[str, object]:
    """The JSON Schema of a configuration file (``steersync schema export --kind config``).

    Every key is optional: a file is deep merged over the packaged defaults.
    """
    schema = Config.model_json_schema(by_alias=True)
    properties = dict(schema.get("properties") or {})
    properties.pop("source_file", None)  # set by the loader, never written in a file
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": CONFIG_SCHEMA_URL,
        **schema,
        "title": "steersync configuration",
        "properties": properties,
    }


def _load_yaml(text: str, origin: str) -> dict[str, Any]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        msg = f"{origin}: invalid YAML: {exc}"
        raise ConfigError(msg) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        msg = f"{origin}: top level must be a mapping"
        raise ConfigError(msg)
    return data


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``base`` with ``override`` merged in. Nested mappings merge recursively."""
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            merged[key] = deep_merge(existing, value)
        else:
            merged[key] = value
    return merged


def _set_nested(data: dict[str, Any], dotted: str, value: Any) -> None:  # noqa: ANN401
    node = data
    *parents, leaf = dotted.split(".")
    for part in parents:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[leaf] = value


def _env_overrides(env: Mapping[str, str]) -> dict[str, Any]:
    mapping = {
        ENV_REMOTE: "remote.url",
        ENV_DEFAULT_BRANCH: "remote.default_branch",
        ENV_CACHE_DIR: "paths.cache_dir",
        ENV_LOG_LEVEL: "logging.level",
        ENV_LOG_FORMAT: "logging.format",
        ENV_GIT_BINARY: "git.binary",
        ENV_GITLAB_API_URL: "gitlab.api_url",
        ENV_GITLAB_PROJECT: "gitlab.project",
    }
    overrides: dict[str, Any] = {}
    for env_name, dotted in mapping.items():
        raw = env.get(env_name)
        if raw is not None and raw != "":
            value: Any = raw.upper() if dotted == "logging.level" else raw
            _set_nested(overrides, dotted, value)
    strict = env.get(ENV_STRICT)
    if strict is not None:
        _set_nested(overrides, "hook.strict", strict.strip().lower() in {"1", "true", "yes", "on"})
    return overrides


def find_config_file(
    workspace_root: Path | None,
    env: Mapping[str, str],
    explicit: Path | None = None,
) -> Path | None:
    """Locate the configuration file using the documented precedence."""
    if explicit is not None:
        if not explicit.is_file():
            msg = f"configuration file not found: {explicit}"
            raise ConfigError(msg)
        return explicit
    from_env = env.get(ENV_CONFIG)
    if from_env:
        candidate = Path(from_env).expanduser()
        if not candidate.is_file():
            msg = f"{ENV_CONFIG} points to a missing file: {candidate}"
            raise ConfigError(msg)
        return candidate
    candidates: list[Path] = []
    if workspace_root is not None:
        candidates.extend(workspace_root / ".kiro" / name for name in CONFIG_FILE_NAMES)
    xdg = env.get("XDG_CONFIG_HOME")
    config_home = (
        Path(xdg).expanduser() if xdg else Path(env.get("HOME", "~")).expanduser() / ".config"
    )
    candidates.extend(config_home / "steersync" / name for name in ("config.yaml", "config.yml"))
    return next((c for c in candidates if c.is_file()), None)


def load_config(
    *,
    workspace_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    explicit: Path | None = None,
) -> Config:
    """Load, merge and validate configuration."""
    environment = os.environ if env is None else env
    data = _load_yaml(default_config_text(), "packaged defaults")
    source = find_config_file(workspace_root, environment, explicit)
    if source is not None:
        try:
            text = source.read_text("utf-8")
        except OSError as exc:
            msg = f"cannot read configuration file {source}: {exc}"
            raise ConfigError(msg) from exc
        data = deep_merge(data, _load_yaml(text, str(source)))
    data = deep_merge(data, _env_overrides(environment))
    data = _migrate_legacy_paths(data, str(source) if source else "configuration")
    data["source_file"] = source
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        msg = f"invalid configuration: {details}"
        raise ConfigError(msg) from exc


def _migrate_legacy_paths(data: dict[str, Any], origin: str) -> dict[str, Any]:
    """Map the pre 0.2 ``paths.*_steering`` keys onto the steering collection."""
    paths_section = data.get("paths")
    if not isinstance(paths_section, dict):
        return data
    if "workspace_lock" in paths_section:
        log.warning(
            "%s: paths.workspace_lock is no longer used; the workspace sync record is kept "
            "at <git dir>/steersync/lock.json. Remove the key.",
            origin,
        )
        paths_section = {k: v for k, v in paths_section.items() if k != "workspace_lock"}
        data = {**data, "paths": paths_section}
    legacy = {k: v for k, v in paths_section.items() if k in _LEGACY_PATH_KEYS}
    if not legacy:
        return data
    migrated = dict(data)
    migrated["paths"] = {k: v for k, v in paths_section.items() if k not in _LEGACY_PATH_KEYS}
    collections = dict(migrated.get("collections") or {})
    for key, value in legacy.items():
        collection, setting = _LEGACY_PATH_KEYS[key]
        existing = collections.get(collection)
        target = dict(existing) if isinstance(existing, dict) else {}
        target[setting] = value
        collections[collection] = target
        log.warning(
            "%s: paths.%s is deprecated; use collections.%s.%s", origin, key, collection, setting
        )
    migrated["collections"] = collections
    return migrated


def validate_remote_url(
    url: str, *, allowed_hosts: tuple[str, ...] = (), allow_local: bool = False
) -> str:
    """Validate a git remote URL and return it unchanged.

    Only ssh://, https://, git@host:path and (optionally) local file URLs are accepted.
    Anything that could be interpreted as a git option or a helper transport is rejected.
    """
    candidate = url.strip()
    if not candidate:
        msg = "remote URL is empty; set remote.url in configuration or STEERSYNC_REMOTE"
        raise ConfigError(msg)
    if candidate.startswith("-") or any(c in candidate for c in "\n\r\0 \t"):
        msg = "remote URL contains illegal characters"
        raise ConfigError(msg)
    if "::" in candidate:
        msg = "remote helper transports (ext::, fd::) are not allowed"
        raise ConfigError(msg)
    host = _remote_host(candidate, allow_local=allow_local)
    if allowed_hosts and host and host.lower() not in allowed_hosts:
        msg = f"remote host {host!r} is not in remote.allowed_hosts"
        raise ConfigError(msg)
    return candidate


def _remote_host(url: str, *, allow_local: bool) -> str | None:
    parts = urlsplit(url)
    if parts.scheme in {"ssh", "https", "git+ssh", "ssh+git"}:
        if not parts.hostname:
            msg = f"remote URL has no host: {url}"
            raise ConfigError(msg)
        return parts.hostname
    if parts.scheme == "file" or url.startswith("/") or _WINDOWS_PATH.match(url):
        if not allow_local:
            msg = "local remotes are disabled; set remote.allow_local to true to permit them"
            raise ConfigError(msg)
        return None
    if parts.scheme in {"http", "git", "ftp", "ftps"}:
        msg = f"insecure remote scheme {parts.scheme!r} is not allowed"
        raise ConfigError(msg)
    if _SCP_LIKE.match(url):
        return url.split(":", 1)[0].rsplit("@", 1)[-1]
    msg = f"unsupported remote URL: {url}"
    raise ConfigError(msg)


def remote_host(url: str) -> str | None:
    """Return the host of a validated remote URL, or ``None`` for local remotes."""
    return _remote_host(url, allow_local=True)
