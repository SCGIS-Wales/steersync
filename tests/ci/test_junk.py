"""Junk (R3) and secret (R4) checks of the CI gate."""

import json

import pytest

from steersync.ci.junk import (
    JunkLimits,
    check_content,
    check_count,
    check_modes,
    check_secrets,
    is_junk_name,
    path_matches,
    sniff_binary,
)
from steersync.ci.model import EXIT_SCOPE, Change, ChangeStatus, exit_code_of
from steersync.config import Config, load_config

LIMITS = JunkLimits()
FAKE_TOKEN = "glpat-" + "x" * 20


@pytest.fixture
def config(env: dict[str, str]) -> Config:
    return load_config(env=env)


def _change(path: str, mode: str = "100644", status: ChangeStatus = "A") -> Change:
    return Change(path, status, "000000", mode, "1" * 40)


# --- modes ----------------------------------------------------------------------------


def test_symlink_exits_20() -> None:
    findings = check_modes([_change("global/steering/x.md", "120000")], LIMITS.allow_executable)
    assert [f.check for f in findings] == ["junk-symlink"]
    assert exit_code_of(findings) == EXIT_SCOPE == 20


def test_submodule_exits_20() -> None:
    findings = check_modes([_change("global/skills/vendor", "160000")], ())
    assert [f.check for f in findings] == ["junk-submodule"]
    assert exit_code_of(findings) == 20


def test_executable_outside_allow_list_exits_20() -> None:
    changes = [
        _change("projects/acme/app/steering/run.sh", "100755"),
        _change("projects/acme/app/skills/x/scripts/renew.sh", "100755"),
        _change("global/skills/x/scripts/sub/a.sh", "100755"),
        _change("projects/acme/app/steering/a.md"),
    ]
    findings = check_modes(changes, LIMITS.allow_executable)
    assert [(f.check, f.path) for f in findings] == [
        ("junk-executable", "projects/acme/app/steering/run.sh")
    ]
    assert "--chmod=-x" in findings[0].message
    assert exit_code_of(findings) == 20


def test_deleted_entries_are_not_checked() -> None:
    changes = [
        Change("a/link", "D", "120000", "000000", "0" * 40),
        Change("a/run.sh", "M", "100755", "000000", "0" * 40),
    ]
    assert check_modes(changes, ()) == []


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("projects/acme/app/skills/x/scripts/a.sh", True),
        ("projects/a/b/c/skills/x/scripts/d/e.py", True),
        ("projects/acme/app/skills/x/a.sh", False),
        ("global/skills/x/scripts/a.sh", True),
        ("global/steering/a.sh", False),
    ],
)
def test_path_matches_double_star(path: str, expected: bool) -> None:
    assert path_matches(path, LIMITS.allow_executable) is expected


# --- binary sniffing ------------------------------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (PNG, "PNG image"),
        (b"\xff\xd8\xff\xe0rest", "JPEG image"),
        (b"GIF89a....", "GIF image"),
        (b"%PDF-1.7\n", "PDF document"),
        (b"PK\x03\x04docx", "ZIP archive"),
        (b"\x1f\x8b\x08\x00", "gzip archive"),
        (b"\x7fELF\x02\x01", "ELF executable"),
        (b"\xcf\xfa\xed\xfe\x07", "Mach-O executable"),
        (b"SQLite format 3\x00rest", "SQLite database"),
        (b"\x00\x00\x00\x01Bud1\x00\x00", ".DS_Store"),
        (b"plain text\x00with a NUL", "binary data (NUL byte)"),
    ],
)
def test_sniff_binary_signatures(data: bytes, kind: str) -> None:
    assert sniff_binary(data) == kind


def test_sniff_portable_executable() -> None:
    header = bytearray(b"MZ" + b"\x90" * 0x3E)
    header[0x3C:0x40] = (0x40).to_bytes(4, "little")
    assert sniff_binary(bytes(header) + b"PE\x00\x00") == "Windows executable"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"# Title\n\nText with unicode \xc3\xa9.\n",
        b"MZ is how this markdown happens to start\n" * 3,
        b"x" * 8000 + b"\x00",  # a NUL byte only past the sniffed prefix
    ],
)
def test_text_is_not_binary(data: bytes) -> None:
    assert sniff_binary(data) is None


# --- content --------------------------------------------------------------------------


def test_png_outside_allow_list_exits_20() -> None:
    findings = check_content(
        "projects/acme/app/skills/x/logo.png", PNG, JunkLimits(allow_binary_ext=())
    )
    assert [f.check for f in findings] == ["junk-binary"]
    assert "PNG image" in findings[0].message
    assert exit_code_of(findings) == 20


def test_allowed_binary_extension_passes() -> None:
    assert check_content("projects/acme/app/skills/x/LOGO.PNG", PNG, LIMITS) == []


def test_ds_store_exits_20() -> None:
    findings = check_content("global/steering/.DS_Store", b"\x00\x00\x00\x01Bud1", LIMITS)
    assert [f.check for f in findings] == ["junk-file"]
    assert exit_code_of(findings) == 20


@pytest.mark.parametrize(
    ("name", "junk"),
    [
        ("a/.DS_Store", True),
        ("a/Thumbs.db", True),
        ("a/DESKTOP.INI", True),
        ("a/notes.md~", True),
        ("a/.notes.md.swp", True),
        ("a/.notes.md.swo", True),
        ("a/notes.md", False),
        ("a/.kiroignore", False),
        ("a/swp", False),
    ],
)
def test_junk_names(name: str, junk: bool) -> None:
    assert is_junk_name(name) is junk


def test_size_limits() -> None:
    limits = JunkLimits(max_file_bytes=10, max_markdown_chars=5)
    findings = check_content("global/steering/a.md", ("é" * 6).encode(), limits)
    assert [f.check for f in findings] == ["junk-size", "junk-size"]
    assert "12 bytes" in findings[0].message
    assert "6 characters" in findings[1].message
    assert check_content("global/steering/a.json", b"x" * 10, limits) == []
    assert check_content("global/steering/a.md", b"x" * 5, limits) == []


def test_count_limit() -> None:
    changes = [_change(f"global/steering/{n}.md") for n in range(3)]
    assert check_count(changes, 3) == []
    findings = check_count(changes, 2)
    assert [(f.check, f.path) for f in findings] == [("junk-count", None)]
    assert "3 files" in findings[0].message
    assert exit_code_of(findings) == 20


# --- secrets --------------------------------------------------------------------------


def test_secret_is_reported_without_its_value(config: Config) -> None:
    data = f"# Notes\n\nUse token {FAKE_TOKEN} here.\n".encode()
    findings = check_secrets("projects/acme/app/steering/a.md", data, config)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.check == "secret"
    assert finding.secret is True
    assert finding.line == 3
    assert finding.exit_code == EXIT_SCOPE == 20
    assert "GitLab personal access token" in finding.message
    for field in finding:
        assert FAKE_TOKEN not in str(field)
        assert "xxxxxxxxxx" not in str(field)


def test_mcp_literal_secret_without_value(config: Config) -> None:
    value = "s3cr3t-literal-value"
    mcp = {
        "mcpServers": {
            "tool": {
                "command": "tool",
                "env": {"API_TOKEN": value, "SAFE": "x", "OTHER_TOKEN": "${OTHER_TOKEN}"},
            }
        }
    }
    data = json.dumps(mcp).encode()
    findings = check_secrets("projects/acme/app/settings/mcp.json", data, config)
    assert len(findings) == 1
    assert findings[0].secret
    assert "API_TOKEN" in findings[0].message
    assert all(value not in str(field) for field in findings[0])
    # The same content under another name is not an mcp.json.
    assert check_secrets("projects/acme/app/settings/lsp.json", data, config) == []


def test_clean_files_and_invalid_json_have_no_secrets(config: Config) -> None:
    assert check_secrets("global/steering/a.md", b"# Clean\n", config) == []
    assert check_secrets("projects/acme/app/settings/mcp.json", b"{not json", config) == []


def test_secret_in_non_utf8_content_is_still_found(config: Config) -> None:
    data = b"\xff\xfe binary prefix " + FAKE_TOKEN.encode()
    findings = check_secrets("global/skills/x/blob.bin", data, config)
    assert [f.check for f in findings] == ["secret"]
    assert FAKE_TOKEN not in findings[0].message
