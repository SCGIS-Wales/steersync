"""The MCP server as Kiro runs it: a subprocess spoken to over standard input and output.

The server starts with no configuration, no repository, no network and no token. Every
read only tool answers, with a result or an error result, and the session stays usable;
nothing but protocol messages reaches standard output while the tools log.
"""

import asyncio
import shutil
import sys
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp import types as mcp_types

from steersync import mcp_server

# Generous for a cold interpreter on a slow CI runner; a healthy run takes a few seconds.
SESSION_SECONDS = 120


def _isolated_environment(tmp_path: Path) -> dict[str, str]:
    """Home, state and configuration under ``tmp_path`` on every platform; git only on PATH,
    so no kiro-cli or steersync of the machine is found."""
    home = tmp_path / "home"
    state = tmp_path / "state"
    home.mkdir()
    state.mkdir()
    git = shutil.which("git")
    assert git is not None
    gitconfig = home / ".gitconfig"
    gitconfig.write_text("[user]\n\tname = J Doe\n\temail = jdoe@corp.example.com\n", "utf-8")
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(state),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(state),
        "PATH": str(Path(git).parent),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "STEERSYNC_NO_KIRO_CHECK": "1",
        "STEERSYNC_LOG_LEVEL": "DEBUG",
        "PYTHONIOENCODING": "utf-8",
    }


def test_stdio_session_survives_errors(tmp_path: Path) -> None:
    env = _isolated_environment(tmp_path)
    # A damaged workspace registry: fleet_status logs a WARNING while it answers.
    registry = Path(env["XDG_STATE_HOME"]) / "steersync" / "workspaces.json"
    registry.parent.mkdir(parents=True)
    registry.write_text("{damaged", encoding="utf-8")
    stderr_path = tmp_path / "server.log"
    not_protocol: list[Exception] = []
    answers: dict[str, bool] = {}

    async def on_message(message: object) -> None:
        if isinstance(message, Exception):  # a line on stdout that is not JSON-RPC
            not_protocol.append(message)

    async def scenario() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "steersync", "mcp"],
            env=env,
            cwd=str(tmp_path),
        )
        with stderr_path.open("w", encoding="utf-8") as errlog, anyio.fail_after(SESSION_SECONDS):
            async with (
                stdio_client(params, errlog=errlog) as (read, write),
                ClientSession(read, write, message_handler=on_message) as session,
            ):
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert len(tools) == 14
                assert {t.name for t in tools} == set(mcp_server.TOOL_SPECS)
                for name in mcp_server.READ_ONLY_TOOLS:
                    result = await session.call_tool(name, {})  # a result or an error result
                    assert isinstance(result, mcp_types.CallToolResult), name
                    assert result.content or result.structured_content, name
                    answers[name] = result.is_error
                assert (await session.list_tools()).tools  # the session is still alive

    asyncio.run(scenario())
    assert set(answers) == set(mcp_server.READ_ONLY_TOOLS)
    assert answers["list_kiro_collections"] is False
    assert answers["fleet_status"] is False
    assert answers["plan_setup"] is True  # no central repository configured
    assert not_protocol == []
    log = stderr_path.read_text(encoding="utf-8")
    assert "WARNING steersync.registry" in log  # logs went to stderr, not stdout
