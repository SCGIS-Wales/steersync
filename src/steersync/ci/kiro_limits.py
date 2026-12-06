"""Documented Kiro hard limits of one submitted file (requirement R6). Pure functions.

The limits come from the steersync lint configuration, so the gate and ``steersync lint``
agree: ``lint.kiro_limits`` (50,000 characters per file, 1 MiB), ``lint.budgets.skill_lines``
(a ``SKILL.md`` body of 500 lines) and ``lint.practice_limits.skill_description_max_chars``
(a skill description of 1,024 characters). The agent resource limits (32 ``file://``
resources, 100,000 resource characters) need the files an agent names, so the lint rule
``agent-resource-budget`` reports them and the gate maps its findings to ``kiro-limit``.

The lint rules that warn about the same limits are listed in :data:`LIMIT_RULES`, so the
gate reports each breach once, as ``kiro-limit``.
"""

from pathlib import PurePosixPath

from steersync.ci.model import EXIT_LINT, Finding
from steersync.config import LintConfig
from steersync.lint import SKILL_FILE
from steersync.steering import parse_front_matter

CHECK = "kiro-limit"
# Lint rules that report a Kiro limit: the gate reports them as kiro-limit, not lint.
LIMIT_RULES = frozenset(
    {"steering-size", "skill-size", "skill-description-length", "agent-resource-budget"}
)
# The one limit lint knows and this module cannot see: it needs the agent's resources.
MAPPED_RULES = frozenset({"agent-resource-budget"})


def _limit(path: str, message: str, line: int | None = None) -> Finding:
    return Finding(CHECK, path, "error", message, EXIT_LINT, line)


def kiro_limit_findings(path: str, data: bytes, config: LintConfig) -> list[Finding]:
    """R6: the Kiro hard limits ``path`` breaks; ``data`` is its exact content."""
    limits = config.kiro_limits
    findings: list[Finding] = []
    if len(data) > limits.file_bytes_skip:
        findings.append(
            _limit(
                path,
                f"{path} is {len(data)} bytes; Kiro skips files over {limits.file_bytes_skip}",
            )
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return findings
    if len(text) > limits.file_chars_truncate:
        findings.append(
            _limit(
                path,
                f"{path} has {len(text)} characters; Kiro truncates a file at "
                f"{limits.file_chars_truncate}",
            )
        )
    if PurePosixPath(path).name == SKILL_FILE:
        findings.extend(_skill_findings(path, text, config))
    return findings


def _skill_findings(path: str, text: str, config: LintConfig) -> list[Finding]:
    front = parse_front_matter(text)
    findings: list[Finding] = []
    lines = front.body.count("\n") + 1
    max_lines = config.budgets.skill_lines
    if lines > max_lines:
        findings.append(
            _limit(
                path,
                f"the SKILL.md body has {lines} lines, over the Agent Skills limit of "
                f"{max_lines}; move detail into references/",
            )
        )
    description = front.metadata.get("description")
    max_chars = config.practice_limits.skill_description_max_chars
    if isinstance(description, str) and len(description) > max_chars:
        findings.append(
            _limit(
                path,
                f"the skill description has {len(description)} characters, over the Agent "
                f"Skills limit of {max_chars}",
                2,
            )
        )
    return findings
