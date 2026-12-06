"""The CI gate's configuration: ``steersync-ci.yaml`` at the root of the central repository.

The gate reads this file from the target branch, never from the proposal (R15). Every key
is optional; a missing file or an empty one means the defaults. The schema is exported with
``steersync schema export --kind ci`` and committed at ``schemas/ci.schema.json``; the
packaged ``steersync-ci.example.yaml`` lists every key with its default.
"""

from importlib import resources
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from steersync.errors import ConfigError

CI_CONFIG_FILE = "steersync-ci.yaml"

Grade = Literal["A", "B", "C", "D", "F"]
DuplicateMode = Literal["gate", "advisory", "off"]
QualityMode = Literal["advisory", "gate"]

# Section 6 of the build brief: rubric signal -> weight. The weights add up to 100.
DEFAULT_WEIGHTS: dict[str, int] = {
    "schema": 20,
    "limits": 15,
    "unique_exact": 10,
    "references": 10,
    "scoping": 10,
    "language": 10,
    "uniqueness_near": 5,
    "purpose": 5,
    "examples": 5,
    "readability": 5,
    "ownership": 5,
}
RUBRIC_SIGNALS: frozenset[str] = frozenset(DEFAULT_WEIGHTS)

DEFAULT_HEDGE_PHRASES: tuple[str, ...] = (
    "try to",
    "if possible",
    "maybe",
    "perhaps",
    "consider",
    "might",
    "could",
    "should probably",
    "generally",
    "as needed",
)


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LimitsConfig(_Section):
    max_file_bytes: int = Field(default=262144, ge=1)
    max_markdown_chars: int = Field(default=50000, ge=1)
    max_files_per_proposal: int = Field(default=200, ge=1)
    # Globs (POSIX paths from the repository root) where mode 100755 is allowed.
    allow_executable: tuple[str, ...] = (
        "projects/**/skills/*/scripts/**",
        "global/skills/*/scripts/**",
    )
    # File extensions (with the dot, lower case) that may hold binary content.
    allow_binary_ext: tuple[str, ...] = (".png", ".svg")


class DuplicatesConfig(_Section):
    exact: DuplicateMode = "gate"
    near_threshold: float = Field(default=0.80, gt=0, le=1)
    overlap_threshold: float = Field(default=0.50, gt=0, le=1)
    short_text_words: int = Field(default=40, ge=1)
    short_text_ratio: float = Field(default=0.90, gt=0, le=1)
    rule_min_words: int = Field(default=8, ge=1)


class QualityConfig(_Section):
    mode: QualityMode = "advisory"
    fail_below_grade: Grade = "F"  # used only when mode is gate
    # Rubric signal -> points. Every signal must be listed and the total must be 100.
    weights: dict[str, int] = Field(default=dict(DEFAULT_WEIGHTS))
    hedge_phrases: tuple[str, ...] = DEFAULT_HEDGE_PHRASES
    always_max_lines: int = Field(default=200, ge=1)
    sentence_max_words: int = Field(default=25, ge=1)

    @field_validator("weights")
    @classmethod
    def _weights(cls, value: dict[str, int]) -> dict[str, int]:
        names = set(value)
        missing, unknown = sorted(RUBRIC_SIGNALS - names), sorted(names - RUBRIC_SIGNALS)
        if missing or unknown:
            msg = f"weights must list every rubric signal (missing {missing}, unknown {unknown})"
            raise ValueError(msg)
        if any(points < 0 for points in value.values()):
            msg = "weights must not be negative"
            raise ValueError(msg)
        total = sum(value.values())
        if total != 100:  # the rubric is out of 100
            msg = f"weights must add up to 100, not {total}"
            raise ValueError(msg)
        return value


class StalenessConfig(_Section):
    require_up_to_date: bool = True


class HousekeepingConfig(_Section):
    stale_days: int = Field(default=14, ge=1)
    close_after_days: int = Field(default=30, ge=1)
    close_superseded: bool = True

    @model_validator(mode="after")
    def _order(self) -> Self:
        if self.close_after_days < self.stale_days:
            msg = "close_after_days must not be less than stale_days"
            raise ValueError(msg)
        return self


class ReportingConfig(_Section):
    note_marker: str = Field(default="steersync-ci:report v1", min_length=1, max_length=100)
    label_prefix: str = Field(default="kiro-gate", min_length=1, max_length=50)
    max_findings_in_note: int = Field(default=50, ge=1)


class CiConfig(_Section):
    """The validated contents of ``steersync-ci.yaml``."""

    model_config = ConfigDict(frozen=True, extra="forbid", title="steersync CI gate configuration")

    version: Literal[1] = 1
    limits: LimitsConfig = LimitsConfig()
    duplicates: DuplicatesConfig = DuplicatesConfig()
    quality: QualityConfig = QualityConfig()
    staleness: StalenessConfig = StalenessConfig()
    housekeeping: HousekeepingConfig = HousekeepingConfig()
    reporting: ReportingConfig = ReportingConfig()


def load_ci_config(text: str | None) -> CiConfig:
    """Parse and validate ``steersync-ci.yaml``; ``None`` or an empty file means the defaults.

    Raises ``ConfigError`` naming the file and, for an invalid value, the dotted field.
    """
    if text is None or not text.strip():
        return CiConfig()
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        msg = f"{CI_CONFIG_FILE}: invalid YAML: {exc}"
        raise ConfigError(msg) from exc
    if data is None:
        return CiConfig()
    if not isinstance(data, dict):
        msg = f"{CI_CONFIG_FILE}: top level must be a mapping"
        raise ConfigError(msg)
    try:
        return CiConfig.model_validate(data)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '(top level)'}: {err['msg']}"
            for err in exc.errors()
        )
        msg = f"{CI_CONFIG_FILE}: invalid configuration: {details}"
        raise ConfigError(msg) from exc


def example_ci_config_text() -> str:
    """The packaged ``steersync-ci.example.yaml``: every key with its default and a comment."""
    packaged = resources.files("steersync.resources").joinpath("steersync-ci.example.yaml")
    return packaged.read_text("utf-8")
