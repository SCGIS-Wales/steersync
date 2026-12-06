"""Junk and secret checks of submitted files (requirements R3 and R4).

Pure functions: modes come from ``git diff --raw`` records, content comes in as bytes. The
limits are plain parameters (``JunkLimits`` or any object with the same attributes, such as
the ``limits`` section of the CI configuration), so this module does not depend on it.
Secret findings never carry the matched value: only the rule's own message and the line.
"""

import json
import re
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import NamedTuple, Protocol

from steersync import kiro_rules
from steersync.ci.model import EXIT_SCOPE, Change, Finding
from steersync.config import Config
from steersync.lint import _secret_findings  # the lint secret scan, reused
from steersync.steering import SteeringDocument

MODE_SYMLINK = "120000"
MODE_SUBMODULE = "160000"
MODE_EXECUTABLE = "100755"
MODE_DELETED = "000000"
SNIFF_BYTES = 8000
MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})

# Files an operating system or an editor leaves behind; never Kiro content.
JUNK_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})
_SWAP_RE = re.compile(r"^\..+\.sw[a-p]$")

# Leading bytes of common binary formats, checked in order.
_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "PNG image"),
    (b"\xff\xd8\xff", "JPEG image"),
    (b"GIF87a", "GIF image"),
    (b"GIF89a", "GIF image"),
    (b"%PDF-", "PDF document"),
    (b"PK\x03\x04", "ZIP archive"),
    (b"PK\x05\x06", "ZIP archive"),
    (b"PK\x07\x08", "ZIP archive"),
    (b"\x1f\x8b", "gzip archive"),
    (b"\x7fELF", "ELF executable"),
    (b"\xfe\xed\xfa\xce", "Mach-O executable"),
    (b"\xfe\xed\xfa\xcf", "Mach-O executable"),
    (b"\xce\xfa\xed\xfe", "Mach-O executable"),
    (b"\xcf\xfa\xed\xfe", "Mach-O executable"),
    (b"\xca\xfe\xba\xbe", "Mach-O universal binary"),
    (b"SQLite format 3\x00", "SQLite database"),
    (b"\x00\x00\x00\x01Bud1", ".DS_Store"),
)


class ContentLimits(Protocol):
    """The limits ``check_content`` reads; ``JunkLimits`` and the CI config both fit."""

    @property
    def max_file_bytes(self) -> int: ...
    @property
    def max_markdown_chars(self) -> int: ...
    @property
    def allow_binary_ext(self) -> tuple[str, ...]: ...


class JunkLimits(NamedTuple):
    """Limits of R3, with the defaults of the example ``steersync-ci.yaml``."""

    max_file_bytes: int = 262_144
    max_markdown_chars: int = 50_000
    max_files_per_proposal: int = 200
    allow_executable: tuple[str, ...] = (
        "projects/**/skills/*/scripts/**",
        "global/skills/*/scripts/**",
    )
    allow_binary_ext: tuple[str, ...] = (".png", ".svg")


def _junk(check: str, path: str | None, message: str) -> Finding:
    return Finding(check, path, "error", message, EXIT_SCOPE)


def path_matches(path: str, patterns: Sequence[str]) -> bool:
    """Whether ``path`` matches one glob; ``**`` spans directories, ``*`` one segment."""
    pure = PurePosixPath(path)
    return any(pure.full_match(pattern) for pattern in patterns)


def check_modes(changes: Sequence[Change], allow_executable: Sequence[str]) -> list[Finding]:
    """R3: symlinks, submodules and executables outside the allow list."""
    findings: list[Finding] = []
    for change in changes:
        mode = change.new_mode
        if change.status == "D" or mode == MODE_DELETED:
            continue
        if mode == MODE_SYMLINK:
            findings.append(_junk("junk-symlink", change.path, f"{change.path} is a symlink"))
        elif mode == MODE_SUBMODULE:
            findings.append(_junk("junk-submodule", change.path, f"{change.path} is a submodule"))
        elif mode == MODE_EXECUTABLE and not path_matches(change.path, allow_executable):
            findings.append(
                _junk(
                    "junk-executable",
                    change.path,
                    f"{change.path} is executable outside the allowed script folders; "
                    f"run: git update-index --chmod=-x {change.path}",
                )
            )
    return findings


def _portable_executable(data: bytes) -> bool:
    if len(data) < 0x40 or not data.startswith(b"MZ"):
        return False
    offset = int.from_bytes(data[0x3C:0x40], "little")
    return data[offset : offset + 4] == b"PE\x00\x00"


def sniff_binary(data: bytes) -> str | None:
    """The kind of binary content ``data`` holds, or None for text."""
    for signature, name in _SIGNATURES:
        if data.startswith(signature):
            return name
    if _portable_executable(data):
        return "Windows executable"
    if b"\x00" in data[:SNIFF_BYTES]:
        return "binary data (NUL byte)"
    return None


def is_junk_name(path: str) -> bool:
    """Whether the file name is one an operating system or editor leaves behind."""
    name = PurePosixPath(path).name
    return name.lower() in JUNK_NAMES or name.endswith("~") or bool(_SWAP_RE.match(name))


def check_content(path: str, data: bytes, limits: ContentLimits) -> list[Finding]:
    """R3: junk file names, binary content and size limits of one file."""
    findings: list[Finding] = []
    if is_junk_name(path):
        findings.append(_junk("junk-file", path, f"{path} is an operating system or editor file"))
    elif (kind := sniff_binary(data)) is not None:
        suffix = PurePosixPath(path).suffix.lower()
        allowed = {ext.lower() for ext in limits.allow_binary_ext}
        if suffix not in allowed:
            findings.append(_junk("junk-binary", path, f"{path} is binary content ({kind})"))
    if len(data) > limits.max_file_bytes:
        findings.append(
            _junk(
                "junk-size",
                path,
                f"{path} has {len(data)} bytes, over the limit of {limits.max_file_bytes}",
            )
        )
    if PurePosixPath(path).suffix.lower() in MARKDOWN_SUFFIXES:
        chars = len(data.decode("utf-8", errors="replace"))
        if chars > limits.max_markdown_chars:
            findings.append(
                _junk(
                    "junk-size",
                    path,
                    f"{path} has {chars} characters, over the Markdown limit of "
                    f"{limits.max_markdown_chars}",
                )
            )
    return findings


def check_count(changes: Sequence[Change], max_files: int) -> list[Finding]:
    """R3: a proposal changing more files than the limit."""
    if len(changes) <= max_files:
        return []
    return [
        _junk(
            "junk-count",
            None,
            f"the proposal changes {len(changes)} files, over the limit of {max_files}",
        )
    ]


def _mcp_secret_messages(path: str, text: str) -> list[str]:
    if PurePosixPath(path).name != "mcp.json":
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    return [
        issue.message for issue in kiro_rules.mcp_issues(data) if issue.rule == "mcp-literal-secret"
    ]


def check_secrets(path: str, data: bytes, config: Config) -> list[Finding]:
    """R4: forbidden patterns and literal secrets in ``mcp.json``, never with the value."""
    text = data.decode("utf-8", errors="replace")
    document = SteeringDocument(path, data, text, None)
    findings = [
        Finding(
            "secret",
            path,
            "error",
            f"{hit.message} ({hit.rule}); remove it and rotate the credential",
            EXIT_SCOPE,
            hit.line,
            secret=True,
        )
        for hit in _secret_findings(document, config.lint)
    ]
    findings.extend(
        Finding("secret", path, "error", message, EXIT_SCOPE, secret=True)
        for message in _mcp_secret_messages(path, text)
    )
    return findings
