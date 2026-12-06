"""The central repository's own settings: ``steersync.central.yaml`` at its root.

Two optional keys::

    format: 1          # layout format of the central repository
    min_client: 0.12.0 # oldest steersync that may push to it

A missing file means format 1 and no minimum. A newer format or a higher minimum than
this steersync supports makes push refuse (:class:`~steersync.errors.ClientTooOldError`)
while pull and status still work and say that an upgrade is needed. Versions are
compared with a small PEP 440 style parser (release numbers, then ``dev``, ``a``,
``b``, ``rc``, final and ``post``), so no extra dependency is needed.
"""

import logging
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from steersync import __version__
from steersync.errors import ConfigError

log = logging.getLogger(__name__)

CENTRAL_META_FILE = "steersync.central.yaml"
SUPPORTED_FORMAT = 1
UPGRADE_HINT = "upgrade with: uv tool upgrade steersync"

_VERSION_RE = re.compile(
    r"""^\s*v?
    (?P<release>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre>a|alpha|b|beta|c|rc|pre|preview)[-_.]?(?P<pre_n>\d*))?
    (?:[-_.]?(?:post|rev|r)[-_.]?(?P<post>\d*))?
    (?:[-_.]?dev[-_.]?(?P<dev>\d*))?
    (?:\+[a-z0-9.]+)?
    \s*$""",
    re.IGNORECASE | re.VERBOSE,
)
_PRE_RANK = {"a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}
_FINAL = 4

VersionKey = tuple[tuple[int, ...], int, int, int, int]


def parse_version(text: str) -> VersionKey:
    """A sortable key for a version such as ``0.12.0``, ``1.0rc1`` or ``0.13.0.dev1``.

    Trailing zeros of the release are ignored (``1.0`` equals ``1.0.0``). Raises
    ValueError for anything else.
    """
    match = _VERSION_RE.match(text)
    if match is None:
        msg = f"not a version: {text!r}"
        raise ValueError(msg)
    release = [int(part) for part in match["release"].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    pre = match["pre"]
    phase = _PRE_RANK[pre.lower()] if pre else _FINAL
    pre_n = int(match["pre_n"] or 0)
    post = -1 if match["post"] is None else int(match["post"] or 0)
    dev = match["dev"]
    if dev is not None and pre is None and match["post"] is None:
        # 1.0.dev1 comes before 1.0a1.
        phase = 0
    # A dev release comes before the release it leads to.
    dev_key = int(dev or 0) if dev is not None else 1 << 30
    return tuple(release), phase, pre_n, post, dev_key


class CentralMeta(BaseModel):
    """The validated content of ``steersync.central.yaml``."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    format: int = Field(default=1, ge=1, strict=True)
    min_client: str | None = None

    @field_validator("min_client", mode="before")
    @classmethod
    def _version_text(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            msg = 'must be a version in quotes, such as "0.12.0"'
            raise ValueError(msg)  # noqa: TRY004 - pydantic expects ValueError
        parse_version(value)
        return value.strip()


def load_central_meta(root: Path) -> CentralMeta:
    """Read ``steersync.central.yaml`` from the root of a central repository checkout."""
    path = root / CENTRAL_META_FILE
    if not path.is_file():
        return CentralMeta()
    try:
        data: Any = yaml.safe_load(path.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        msg = f"{CENTRAL_META_FILE} in the central repository cannot be read: {exc}"
        raise ConfigError(msg) from exc
    if data is None:
        return CentralMeta()
    if not isinstance(data, dict):
        msg = f"{CENTRAL_META_FILE} in the central repository must be a mapping"
        raise ConfigError(msg)
    unknown = sorted(str(key) for key in data if key not in CentralMeta.model_fields)
    if unknown:
        log.warning(
            "%s in the central repository has unknown key(s) %s; they are ignored",
            CENTRAL_META_FILE,
            ", ".join(unknown),
        )
    try:
        return CentralMeta.model_validate(data)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        msg = f"{CENTRAL_META_FILE} in the central repository is invalid: {details}"
        raise ConfigError(msg) from exc


def upgrade_needed(meta: CentralMeta, client_version: str = __version__) -> str | None:
    """Why this steersync is too old for the central repository, or ``None``."""
    have = client_version
    if meta.min_client is not None and parse_version(meta.min_client) > parse_version(have):
        return (
            f"the central repository needs steersync {meta.min_client} or later "
            f"(you have {have}); {UPGRADE_HINT}"
        )
    if meta.format > SUPPORTED_FORMAT:
        return (
            f"the central repository uses layout format {meta.format}, which needs a newer "
            f"steersync (you have {have}, which reads format {SUPPORTED_FORMAT}); {UPGRADE_HINT}"
        )
    return None
