"""What this machine last proposed on each proposal branch.

With a stable branch per project and user (``kiro-config/{project}/{user}``) the branch name
no longer carries the content hash, so ``fleet`` and ``status`` cannot tell from the name
alone whether a branch holds exactly the local content. After every successful push the
digest of the proposed content is recorded here, keyed by the central repository (without
credentials) and the branch; a row is "proposed" while that branch still exists and its
recorded digest matches the local content.

The file is ``<state_root>/proposals.json``. Reading never fails: a missing or damaged
file is an empty record. Writing is atomic (a temporary file, then a rename).
"""

import json
import logging
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

from steersync import gitops, paths

log = logging.getLogger(__name__)
FILE_NAME = "proposals.json"
_LOCK = threading.Lock()  # fleet pushes run on worker threads


def state_path(env: Mapping[str, str]) -> Path:
    return paths.state_root(env) / FILE_NAME


def _key(url: str, branch: str) -> str:
    return f"{gitops.redact_url(url)}#{branch}"


def _read(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def recorded_digest(env: Mapping[str, str], url: str, branch: str) -> str | None:
    """The digest last proposed on ``branch`` of ``url`` from this machine, if any."""
    return _read(state_path(env)).get(_key(url, branch))


def record(env: Mapping[str, str], url: str, branch: str, digest: str) -> None:
    """Remember that ``branch`` of ``url`` now holds content ``digest``.

    A failure to write is logged, never raised: the push itself has succeeded.
    """
    path = state_path(env)
    with _LOCK:
        data = _read(path)
        data[_key(url, branch)] = digest
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".proposals-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
            Path(tmp).replace(path)
        except OSError as exc:
            log.warning("could not record the proposal in %s: %s", path, exc)
