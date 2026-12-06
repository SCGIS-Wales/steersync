"""The command line progress bar of push and pull, fed by :mod:`steersync.progress` ticks.

The bar is a rich ``Progress`` on standard error. Ticks move it at once; between ticks a
timer reads the meter five times a second, so a phase that git does not measure still
moves by its expected duration. The bar never goes backwards and is removed on exit.
"""

import contextlib
import os
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager

from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
)

from steersync import sync
from steersync.config import Config
from steersync.progress import Meter, OnTick, Tick, advance, read

REFRESH_PER_SECOND = 5


def enabled(*, quiet: bool, as_json: bool, stderr_tty: bool) -> bool:
    """A bar only on a terminal, and neither with ``--quiet`` nor with ``--json``."""
    return stderr_tty and not quiet and not as_json


@contextlib.contextmanager
def bar(
    console: Console,
    label: str,
    weights: Mapping[str, float],
    expected: Mapping[str, float],
    *,
    clock: Callable[[], float] = time.monotonic,
) -> Generator[OnTick]:
    """A progress bar for one run; the context value takes the run's ticks.

    On a normal exit the bar is drawn complete once, then removed.
    """
    lock = threading.Lock()
    state: dict[str, Meter] = {}
    stop = threading.Event()
    columns = (
        TextColumn("{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TimeRemainingColumn(),
    )
    with Progress(
        *columns,
        console=console,
        transient=True,
        auto_refresh=False,
        redirect_stdout=False,
        redirect_stderr=False,
    ) as display:
        task = display.add_task(label, total=1.0)

        def draw() -> None:
            with lock:
                meter = state.get("meter")
                if meter is None:
                    return
                meter = read(meter, clock(), weights, expected)
                state["meter"] = meter
                description = f"{label}  {meter.message}" if meter.message else label
                display.update(task, completed=meter.shown, description=description)
                display.refresh()

        def on_tick(tick: Tick) -> None:
            with lock:
                state["meter"] = advance(state.get("meter"), tick, clock())

        def timer() -> None:
            while not stop.wait(1 / REFRESH_PER_SECOND):
                draw()

        ticker = threading.Thread(target=timer, name="steersync-progress", daemon=True)
        ticker.start()
        try:
            yield on_tick
        finally:
            stop.set()
            ticker.join()
        with lock:
            display.update(task, completed=1.0)
            display.refresh()


def command_bar(
    config: Config,
    action: sync.Action,
    *,
    label: str | None = None,
    quiet: bool,
    as_json: bool,
) -> AbstractContextManager[OnTick | None]:
    """The bar of ``steersync push`` or ``pull`` on standard error, or ``None`` when
    :func:`enabled` says no."""
    if not enabled(quiet=quiet, as_json=as_json, stderr_tty=sys.stderr.isatty()):
        return contextlib.nullcontext(None)
    return bar(
        Console(stderr=True, highlight=False),
        label or action,
        sync.phase_weights(config, action),
        sync.expected_seconds(config, os.environ),
    )
