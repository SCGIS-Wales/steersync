"""The progress model: git progress parsing, weighted phases, estimates and learned timings."""

import json
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from steersync.progress import (
    Phase,
    Tick,
    advance,
    estimate,
    expected_for,
    learning,
    load_timings,
    overall,
    parse_git_progress,
    read,
    record_timing,
    transfer_fraction,
)

PUSH = {"lint": 5, "refresh": 15, "commit": 5, "transfer": 55, "merge-request": 20}
PULL = {"refresh": 60, "apply": 40}


def test_parse_git_progress() -> None:
    assert parse_git_progress("Writing objects:  45% (9/20), 1.2 MiB | 800 KiB/s") == (
        "Writing objects",
        0.45,
    )
    assert parse_git_progress("remote: Compressing objects: 100% (3/3), done.") == (
        "Compressing objects",
        1.0,
    )
    assert parse_git_progress("To gitlab.example.com:team/repo.git") is None
    assert parse_git_progress("") is None


def test_transfer_fraction_folds_stages() -> None:
    assert transfer_fraction("Counting objects", 1.0, "send") == pytest.approx(0.05)
    assert transfer_fraction("Compressing objects", 0.0, "send") == pytest.approx(0.05)
    assert transfer_fraction("Writing objects", 0.5, "send") == pytest.approx(0.6)
    assert transfer_fraction("Writing objects", 1.0, "send") == pytest.approx(1.0)
    assert transfer_fraction("Counting objects", 0.5, "receive") == pytest.approx(0.1)
    assert transfer_fraction("Compressing objects", 1.0, "receive") == pytest.approx(0.2)
    assert transfer_fraction("Receiving objects", 0.5, "receive") == pytest.approx(0.55)
    assert transfer_fraction("Unpacking objects", 1.0, "receive") == pytest.approx(0.9)
    assert transfer_fraction("Resolving deltas", 1.0, "receive") == pytest.approx(1.0)
    assert transfer_fraction("Enumerating objects", 0.5, "send") is None
    assert transfer_fraction("Receiving objects", 0.5, "send") is None
    assert transfer_fraction("Writing objects", 0.5, "receive") is None


def test_transfer_fraction_clamps() -> None:
    assert transfer_fraction("Writing objects", 2.0, "send") == pytest.approx(1.0)
    assert transfer_fraction("Writing objects", -1.0, "send") == pytest.approx(0.2)


def test_overall_is_weighted() -> None:
    assert overall("lint", 0.0, PUSH) == 0.0
    assert overall("transfer", 0.5, PUSH) == pytest.approx(0.525)
    assert overall("merge-request", 1.0, PUSH) == 1.0
    assert overall("apply", 0.5, PULL) == pytest.approx(0.8)


def test_overall_of_an_unknown_phase_is_zero() -> None:
    assert overall("lint", 1.0, PULL) == 0.0
    assert overall("lint", 1.0, {}) == 0.0


def test_estimate_waits_at_ninety_percent() -> None:
    assert estimate(1.0, 2.0) == 0.5
    assert estimate(100.0, 2.0) == 0.9
    assert estimate(1.0, 0.0) == 0.9
    assert estimate(-1.0, 2.0) == 0.0


def test_meter_never_goes_backwards() -> None:
    expected = dict.fromkeys(PUSH, 1.0)
    meter = read(advance(None, Tick("transfer", 0.8, "writing"), 0.0), 0.0, PUSH, expected)
    later = read(advance(meter, Tick("transfer", 0.1, "retry"), 1.0), 1.0, PUSH, expected)
    assert later.shown == meter.shown
    assert later.message == "retry"


def test_meter_estimates_a_phase_without_measure() -> None:
    expected = dict.fromkeys(PUSH, 2.0)
    meter = advance(None, Tick("lint", None, "linting"), 10.0)
    assert read(meter, 10.0, PUSH, expected).shown == 0.0
    halfway = read(meter, 11.0, PUSH, expected)
    assert halfway.shown == pytest.approx(0.025)
    waiting = read(halfway, 100.0, PUSH, expected)
    assert waiting.shown == pytest.approx(0.045)


def test_meter_restarts_the_clock_on_a_new_phase() -> None:
    meter = advance(None, Tick("lint", None, ""), 0.0)
    same = advance(meter, Tick("lint", 1.0, "done"), 5.0)
    assert same.phase_started == 0.0
    moved = advance(same, Tick("refresh", None, ""), 7.0)
    assert moved.phase_started == 7.0
    assert moved.fraction is None


def test_meter_uses_a_default_for_a_missing_expectation() -> None:
    meter = advance(None, Tick("apply", None, ""), 0.0)
    assert read(meter, 1.0, PULL, {}).shown > 0.6


@given(st.lists(st.floats(0, 1), min_size=1, max_size=20))
def test_shown_is_monotonic(fractions: list[float]) -> None:
    expected = dict.fromkeys(PUSH, 1.0)
    meter, last = None, 0.0
    for index, fraction in enumerate(fractions):
        meter = read(
            advance(meter, Tick("transfer", fraction, ""), float(index)),
            float(index),
            PUSH,
            expected,
        )
        assert meter.shown >= last
        last = meter.shown


def test_timings_are_a_moving_average(tmp_path: Path) -> None:
    path = tmp_path / "state" / "timings.json"
    record_timing(path, "host:transfer", 10.0)
    record_timing(path, "host:transfer", 20.0)
    assert load_timings(path)["host:transfer"] == pytest.approx(13.0)


def test_missing_or_damaged_timings_are_empty(tmp_path: Path) -> None:
    path = tmp_path / "timings.json"
    assert load_timings(path) == {}
    path.write_text("not json", encoding="utf-8")
    assert load_timings(path) == {}
    path.write_text(json.dumps(["a"]), encoding="utf-8")
    assert load_timings(path) == {}
    path.write_text(json.dumps({"a:b": 2, "c:d": "x", "e:f": -1, "g:h": True}), encoding="utf-8")
    assert load_timings(path) == {"a:b": 2.0}
    record_timing(path, "a:b", 4.0, alpha=0.5)
    assert load_timings(path) == {"a:b": 3.0}


def test_expected_for_prefers_learned_timings() -> None:
    base = {"refresh": 3.0, "apply": 1.0}
    timings = {"gitlab.example.com:refresh": 7.5, "other.example.com:apply": 9.0}
    assert expected_for(base, timings, "gitlab.example.com") == {"refresh": 7.5, "apply": 1.0}


def test_learning_records_each_finished_phase() -> None:
    now = [0.0]
    recorded: list[tuple[Phase, float]] = []
    seen: list[Tick] = []
    on_tick = learning(
        seen.append, PUSH, lambda p, s: recorded.append((p, s)), clock=lambda: now[0]
    )
    for at, tick in [
        (0.0, Tick("lint", None, "")),
        (1.0, Tick("lint", 1.0, "")),
        (2.0, Tick("refresh", 0.5, "")),
        (5.0, Tick("transfer", None, "")),
        (9.0, Tick("merge-request", None, "")),
        (10.0, Tick("merge-request", 1.0, "pushed")),
        (11.0, Tick("merge-request", 1.0, "again")),
        (12.0, Tick("lint", None, "late")),
    ]:
        now[0] = at
        on_tick(tick)
    assert recorded == [("lint", 2.0), ("refresh", 3.0), ("transfer", 4.0), ("merge-request", 1.0)]
    assert len(seen) == 8


def test_learning_skips_a_last_phase_with_nothing_to_do() -> None:
    recorded: list[Phase] = []
    on_tick = learning(lambda _: None, PULL, lambda p, _: recorded.append(p), clock=lambda: 0.0)
    on_tick(Tick("refresh", None, ""))
    on_tick(Tick("apply", 1.0, "applied 0 change(s)"))
    assert recorded == ["refresh"]


def test_learning_survives_a_failing_record() -> None:
    def broken(phase: Phase, seconds: float) -> None:
        raise OSError("read only")

    seen: list[Tick] = []
    on_tick = learning(seen.append, PULL, broken, clock=lambda: 0.0)
    on_tick(Tick("refresh", None, ""))
    on_tick(Tick("apply", None, ""))
    assert len(seen) == 2
