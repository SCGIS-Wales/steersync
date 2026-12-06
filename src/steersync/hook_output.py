"""Keep what a Kiro session hook prints within ``hook.max_output_chars``.

Kiro CLI 3.6 saves hook output longer than 3,000 characters to a file and passes only
its start to the agent. ``steersync pull --quiet --best-effort`` runs as that hook, so
it collects everything it prints and writes at most the configured number of characters,
ending with a note that says how to see the rest.
"""

import io
import sys
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout

import click

from steersync.config import HookConfig

_LIMIT_KEY = "steersync.hook_output_chars"
CUT_NOTE = "\nsteersync: output cut to {limit} characters; run steersync pull to see all of it\n"


def bound(stdout: str, stderr: str, limit: int) -> tuple[str, str]:
    """Return ``stdout`` and ``stderr`` cut so that together they fit in ``limit``.

    Errors come first: stderr keeps its start, stdout gets what is left, and the note
    ends stderr.
    """
    if len(stdout) + len(stderr) <= limit:
        return stdout, stderr
    note = CUT_NOTE.format(limit=limit)
    budget = max(limit - len(note), 0)
    kept_err = stderr[:budget]
    kept_out = stdout[: budget - len(kept_err)]
    return kept_out, kept_err + note


def set_limit(ctx: click.Context, chars: int) -> None:
    """Record ``hook.max_output_chars`` once the configuration is loaded."""
    ctx.meta[_LIMIT_KEY] = chars


@contextmanager
def bounded(ctx: click.Context) -> Generator[None]:
    """Collect stdout and stderr, then write them within the limit set on ``ctx``."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            yield
    finally:
        limit = ctx.meta.get(_LIMIT_KEY, HookConfig().max_output_chars)
        text_out, text_err = bound(out.getvalue(), err.getvalue(), limit)
        sys.stdout.write(text_out)
        sys.stdout.flush()
        sys.stderr.write(text_err)
        sys.stderr.flush()
