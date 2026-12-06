"""steersync-ci.yaml: defaults, validation, the example file and the exported schema."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from steersync import schema
from steersync.ci.ci_config import (
    CI_CONFIG_FILE,
    DEFAULT_HEDGE_PHRASES,
    DEFAULT_WEIGHTS,
    CiConfig,
    example_ci_config_text,
    load_ci_config,
)
from steersync.cli import main
from steersync.errors import ConfigError

SCHEMAS = Path(__file__).parent.parent.parent / "schemas"


def test_the_config_file_name() -> None:
    assert CI_CONFIG_FILE == "steersync-ci.yaml"


@pytest.mark.parametrize("text", [None, "", "   \n", "# only a comment\n", "~\n"])
def test_no_file_or_an_empty_file_means_the_defaults(text: str | None) -> None:
    assert load_ci_config(text) == CiConfig()


def test_the_defaults_match_the_brief() -> None:
    config = CiConfig()
    assert config.version == 1
    assert config.limits.max_file_bytes == 262144
    assert config.limits.max_markdown_chars == 50000
    assert config.limits.max_files_per_proposal == 200
    assert config.limits.allow_executable == (
        "projects/**/skills/*/scripts/**",
        "global/skills/*/scripts/**",
    )
    assert config.limits.allow_binary_ext == (".png", ".svg")
    assert config.duplicates.exact == "gate"
    assert config.duplicates.near_threshold == pytest.approx(0.80)
    assert config.duplicates.overlap_threshold == pytest.approx(0.50)
    assert config.duplicates.short_text_words == 40
    assert config.duplicates.short_text_ratio == pytest.approx(0.90)
    assert config.duplicates.rule_min_words == 8
    assert config.quality.mode == "advisory"
    assert config.quality.fail_below_grade == "F"
    assert config.quality.weights == DEFAULT_WEIGHTS
    assert sum(config.quality.weights.values()) == 100
    assert config.quality.hedge_phrases == DEFAULT_HEDGE_PHRASES
    assert config.quality.always_max_lines == 200
    assert config.quality.sentence_max_words == 25
    assert config.staleness.require_up_to_date is True
    assert config.housekeeping.stale_days == 14
    assert config.housekeeping.close_after_days == 30
    assert config.housekeeping.close_superseded is True
    assert config.reporting.note_marker == "steersync-ci:report v1"
    assert config.reporting.label_prefix == "kiro-gate"
    assert config.reporting.max_findings_in_note == 50


def test_a_partial_file_keeps_the_other_defaults() -> None:
    config = load_ci_config("duplicates:\n  exact: advisory\nquality:\n  mode: gate\n")
    assert config.duplicates.exact == "advisory"
    assert config.duplicates.near_threshold == pytest.approx(0.80)
    assert config.quality.mode == "gate"
    assert config.limits == CiConfig().limits


def test_the_config_is_frozen() -> None:
    config = CiConfig()
    with pytest.raises(ValueError, match="frozen"):
        config.version = 1  # type: ignore[misc]
    with pytest.raises(ValueError, match="frozen"):
        config.limits.max_file_bytes = 1  # type: ignore[misc]


def test_weights_must_add_up_to_100() -> None:
    weights = {**DEFAULT_WEIGHTS, "schema": 25}
    text = yaml.safe_dump({"quality": {"weights": weights}})
    with pytest.raises(ConfigError, match=r"steersync-ci\.yaml.*quality\.weights.*add up to 100"):
        load_ci_config(text)


def test_reweighted_signals_are_accepted() -> None:
    weights = {**DEFAULT_WEIGHTS, "schema": 25, "ownership": 0}
    config = load_ci_config(yaml.safe_dump({"quality": {"weights": weights}}))
    assert config.quality.weights["schema"] == 25


@pytest.mark.parametrize(
    ("weights", "message"),
    [
        ({k: v for k, v in DEFAULT_WEIGHTS.items() if k != "ownership"}, "missing"),
        ({**DEFAULT_WEIGHTS, "typo": 0}, "unknown"),
        ({**DEFAULT_WEIGHTS, "schema": 30, "limits": -5}, "negative"),
    ],
)
def test_weights_name_every_signal_once(weights: dict[str, int], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_ci_config(yaml.safe_dump({"quality": {"weights": weights}}))


@pytest.mark.parametrize(
    ("text", "field"),
    [
        ("version: 2\n", "version"),
        ("duplicates:\n  exact: sometimes\n", "duplicates.exact"),
        ("duplicates:\n  near_threshold: 1.5\n", "duplicates.near_threshold"),
        ("quality:\n  fail_below_grade: E\n", "quality.fail_below_grade"),
        ("quality:\n  mode: strict\n", "quality.mode"),
        ("limits:\n  max_file_bytes: 0\n", "limits.max_file_bytes"),
        ("limits:\n  unknown_key: 1\n", "limits.unknown_key"),
        ("surprise: true\n", "surprise"),
        ("housekeeping:\n  stale_days: 40\n", "housekeeping"),
        ("reporting:\n  label_prefix: ''\n", "reporting.label_prefix"),
    ],
)
def test_an_invalid_value_names_the_file_and_the_field(text: str, field: str) -> None:
    with pytest.raises(ConfigError) as caught:
        load_ci_config(text)
    message = str(caught.value)
    assert message.startswith(f"{CI_CONFIG_FILE}: invalid configuration:")
    assert f"{field}:" in message


def test_malformed_yaml_names_the_file() -> None:
    with pytest.raises(ConfigError, match=r"^steersync-ci\.yaml: invalid YAML"):
        load_ci_config("limits: [unclosed\n")


@pytest.mark.parametrize("text", ["- a\n- b\n", "just a string\n", "42\n"])
def test_the_top_level_must_be_a_mapping(text: str) -> None:
    with pytest.raises(ConfigError, match=r"^steersync-ci\.yaml: top level must be a mapping"):
        load_ci_config(text)


def test_the_example_file_loads_and_equals_the_defaults() -> None:
    text = example_ci_config_text()
    assert load_ci_config(text) == CiConfig()
    # Every key is written out, not left to the defaults.
    data = yaml.safe_load(text)
    expected = CiConfig().model_dump(mode="json")
    assert data == expected


def test_the_ci_schema_is_exported_and_committed(tmp_path: Path) -> None:
    """Golden: regenerate with `steersync schema export --kind ci --out schemas`."""
    committed = json.loads((SCHEMAS / "ci.schema.json").read_text(encoding="utf-8"))
    assert committed == json.loads(json.dumps(schema.json_schema("ci"), sort_keys=True))
    result = CliRunner().invoke(main, ["schema", "export", "--kind", "ci", "--out", str(tmp_path)])
    assert result.exit_code == 0, result.output
    generated = (tmp_path / "ci.schema.json").read_text(encoding="utf-8")
    assert json.loads(generated) == committed
    assert committed["title"] == "steersync CI gate configuration"
    assert committed["additionalProperties"] is False
