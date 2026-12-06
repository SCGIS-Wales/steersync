"""The progress model: one typed event, weighted phases and a meter that never goes back.

A run (a push or a pull) is a fixed sequence of phases. Each phase reports a fraction when
git measures it (``git --progress``) and nothing otherwise; a phase without a measure moves
by elapsed time against its expected duration, up to 90 percent of the phase, then waits.
Expected durations can be learned per remote host as a moving average.

Everything here is a pure function except :func:`load_timings`, :func:`record_timing` and
:func:`learning`, which keep the learned durations.
"""

import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal, NamedTuple

log = logging.getLogger(__name__)

Phase = Literal["lint", "refresh", "commit", "transfer", "merge-request", "apply"]
Direction = Literal["send", "receive"]


class Tick(NamedTuple):
    """One progress event from a running push or pull."""

    phase: Phase
    fraction: float | None  # 0..1 inside the phase; None: no measure
    message: str


OnTick = Callable[[Tick], None]


class Meter(NamedTuple):
    """What a progress display shows, folded from ticks and the clock."""

    phase: Phase
    fraction: float | None
    phase_started: float
    shown: float  # 0..1 of the whole run, never decreases
    message: str


# An estimated phase stops here until it ends, so the bar never claims a finished phase.
ESTIMATE_CEILING = 0.9
# Expected seconds for a phase that the configuration does not name.
DEFAULT_EXPECTED_SECONDS = 1.0

_GIT_PROGRESS = re.compile(r"^(?:remote:\s*)?([A-Za-z][A-Za-z ]*?):\s+(\d{1,3})%")

# Where each git stage lands inside the transfer, per direction: (start, end).
_STAGES: Mapping[Direction, Mapping[str, tuple[float, float]]] = {
    "send": {
        "Counting objects": (0.0, 0.05),
        "Compressing objects": (0.05, 0.20),
        "Writing objects": (0.20, 1.0),
    },
    "receive": {
        "Counting objects": (0.0, 0.20),
        "Compressing objects": (0.0, 0.20),
        "Receiving objects": (0.20, 0.90),
        # A small fetch unpacks loose objects instead of receiving a pack.
        "Unpacking objects": (0.20, 0.90),
        "Resolving deltas": (0.90, 1.0),
    },
}


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def parse_git_progress(text: str) -> tuple[str, float] | None:
    """The stage and fraction of one ``git --progress`` line, or ``None`` for other output."""
    match = _GIT_PROGRESS.match(text.strip())
    if match is None:
        return None
    return match.group(1), _clamp(int(match.group(2)) / 100)


def transfer_fraction(stage: str, fraction: float, direction: Direction) -> float | None:
    """Fold one git stage into a single fraction of the transfer; ``None`` for other stages."""
    span = _STAGES[direction].get(stage)
    if span is None:
        return None
    start, end = span
    return start + (end - start) * _clamp(fraction)


def overall(phase: Phase, fraction: float, weights: Mapping[str, float]) -> float:
    """The fraction of the whole run: the weights before ``phase`` plus ``fraction`` of its
    own weight, over the total. A phase the weights do not name counts as nothing."""
    total = sum(weights.values())
    if total <= 0 or phase not in weights:
        return 0.0
    before = 0.0
    for name, weight in weights.items():
        if name == phase:
            break
        before += weight
    return _clamp((before + _clamp(fraction) * weights[phase]) / total)


def estimate(elapsed: float, expected: float) -> float:
    """The fraction of a phase without a measure: elapsed over expected, at most 90 percent."""
    if expected <= 0:
        return ESTIMATE_CEILING
    return _clamp(elapsed / expected, 0.0, ESTIMATE_CEILING)


def advance(meter: Meter | None, tick: Tick, now: float) -> Meter:
    """Take one tick. A new phase restarts the phase clock; ``shown`` is kept as it is."""
    if meter is None or meter.phase != tick.phase:
        shown = 0.0 if meter is None else meter.shown
        return Meter(tick.phase, tick.fraction, now, shown, tick.message)
    fraction = meter.fraction if tick.fraction is None else tick.fraction
    return meter._replace(fraction=fraction, message=tick.message)


def read(
    meter: Meter, now: float, weights: Mapping[str, float], expected: Mapping[str, float]
) -> Meter:
    """The meter at ``now``: the measured fraction, or an estimate, and never less than before."""
    fraction = meter.fraction
    if fraction is None:
        seconds = expected.get(meter.phase, DEFAULT_EXPECTED_SECONDS)
        fraction = estimate(now - meter.phase_started, seconds)
    return meter._replace(shown=max(meter.shown, overall(meter.phase, fraction, weights)))


def expected_for(
    base: Mapping[str, float], timings: Mapping[str, float], host: str
) -> dict[str, float]:
    """Expected seconds per phase: the configured values, replaced by what was learned for
    ``host`` (keys ``"{host}:{phase}"``)."""
    return {phase: timings.get(f"{host}:{phase}", seconds) for phase, seconds in base.items()}


def load_timings(path: Path) -> dict[str, float]:
    """Learned seconds by ``"{host}:{phase}"``; empty when missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(key): float(value)
        for key, value in data.items()
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0
    }


def record_timing(path: Path, key: str, seconds: float, *, alpha: float = 0.3) -> None:
    """Keep ``alpha * seconds + (1 - alpha) * old`` under ``key``, written atomically."""
    timings = load_timings(path)
    old = timings.get(key)
    timings[key] = seconds if old is None else alpha * seconds + (1 - alpha) * old
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = json.dumps(timings, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.chmod(0o600)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def learning(
    on_tick: OnTick,
    weights: Mapping[str, float],
    record: Callable[[Phase, float], None],
    *,
    clock: Callable[[], float] = time.monotonic,
) -> OnTick:
    """Wrap ``on_tick`` so each finished phase reports its duration to ``record``.

    A phase finishes when the next phase starts, and the last phase of ``weights`` when it
    reaches 1.0. A last phase that starts and ends with the same tick (a run with nothing
    to do) is not recorded, and neither is a phase twice. A failing ``record`` is logged
    and never stops the run.
    """
    last = next(reversed(list(weights)), None)
    running: dict[Phase, float] = {}  # at most one phase and its start
    finished: set[Phase] = set()

    def finish(phase: Phase) -> None:
        seconds = max(0.0, clock() - running.pop(phase))
        finished.add(phase)
        try:
            record(phase, seconds)
        except OSError as exc:
            log.debug("could not record the duration of %s: %s", phase, exc)

    def tick(event: Tick) -> None:
        phase = event.phase
        ends = phase == last and event.fraction == 1.0
        if phase not in running and phase not in finished:
            for previous in list(running):
                finish(previous)
            if ends:
                finished.add(phase)
            else:
                running[phase] = clock()
        elif ends and phase in running:
            finish(phase)
        on_tick(event)

    return tick
