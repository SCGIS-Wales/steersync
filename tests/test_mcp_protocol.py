"""The MCP server against clients of each protocol revision the SDK speaks.

2025-11-25 is reached through the ``initialize`` handshake and 2026-07-28 through the
``server/discover`` probe. Both run JSON-RPC over the SDK's in-memory streams, as a stdio
client would, rather than the direct in-process dispatch the other MCP tests use.

The tools/list snapshot lives in ``tests/golden/mcp_tools.json``. Regenerate it after an
intended change with ``STEERSYNC_UPDATE_GOLDEN=1 uv run pytest tests/test_mcp_protocol.py``
and review the diff.
"""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp import types as mcp_types
from mcp.client._memory import InMemoryTransport
from mcp.shared.message import SessionMessage
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS

from steersync import mcp_server

GOLDEN_TOOLS = Path(__file__).parent / "golden" / "mcp_tools.json"
LEGACY = "2025-11-25"
MODERN = "2026-07-28"
REVISIONS = (LEGACY, MODERN)

Elicitation = Callable[[Any, mcp_types.ElicitRequestParams], Awaitable[mcp_types.ElicitResult]]


class Deprecated:
    """Client callbacks for Sampling, Roots and Logging that record every use.

    Offering them advertises the capabilities, so a server that relied on them would use them.
    """

    def __init__(self) -> None:
        self.used: list[str] = []

    async def sampling(
        self, context: Any, params: mcp_types.CreateMessageRequestParams
    ) -> mcp_types.ErrorData:
        del context, params
        self.used.append("sampling")
        return mcp_types.ErrorData(code=-32601, message="not offered by this test client")

    async def roots(self, context: Any) -> mcp_types.ListRootsResult:
        del context
        self.used.append("roots")
        return mcp_types.ListRootsResult(roots=[])

    async def logging(self, params: mcp_types.LoggingMessageNotificationParams) -> None:
        del params
        self.used.append("logging")


def client(
    revision: str, *, elicitation: Elicitation | None = None, deprecated: Deprecated | None = None
) -> Client:
    """A client that negotiates ``revision`` with a fresh server over JSON-RPC streams."""
    server = mcp_server.build_server()
    target: Any = server if revision == LEGACY else InMemoryTransport(server)
    return Client(
        target,
        mode="legacy" if revision == LEGACY else "auto",
        elicitation_callback=elicitation,  # type: ignore[arg-type]
        sampling_callback=deprecated.sampling if deprecated else None,
        list_roots_callback=deprecated.roots if deprecated else None,
        logging_callback=deprecated.logging if deprecated else None,
        log_level="debug" if deprecated and revision == MODERN else None,
    )


def session(revision: str, action: Callable[[Client], Awaitable[Any]], **options: Any) -> Any:
    async def run() -> Any:
        async with client(revision, **options) as connected:
            assert connected.protocol_version == revision
            return await action(connected)

    return asyncio.run(run())


def text_of(result: mcp_types.CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, mcp_types.TextContent))


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def test_the_sdk_speaks_both_revisions() -> None:
    assert LEGACY in HANDSHAKE_PROTOCOL_VERSIONS
    assert MODERN in MODERN_PROTOCOL_VERSIONS
    assert mcp_types.LATEST_PROTOCOL_VERSION == MODERN


@pytest.mark.parametrize("revision", REVISIONS)
def test_negotiated_version_and_capabilities(revision: str) -> None:
    async def handshake(c: Client) -> tuple[str, mcp_types.ServerCapabilities, str | None]:
        return c.protocol_version, c.server_capabilities, c.instructions

    version, capabilities, instructions = session(revision, handshake)
    assert version == revision
    assert capabilities.tools is not None
    assert capabilities.resources is not None
    assert capabilities.prompts is not None
    assert capabilities.logging is None  # steersync never logs through MCP
    assert instructions
    assert "kiro_check" in instructions


@pytest.mark.parametrize("revision", REVISIONS)
def test_tools_resources_and_prompts(revision: str, in_project: Path) -> None:
    deprecated = Deprecated()

    async def round_trip(c: Client) -> dict[str, Any]:
        tools = (await c.list_tools()).tools
        listed = await c.call_tool("list_kiro_collections", {})
        check = await c.call_tool("kiro_check", {})
        resources = (await c.list_resources()).resources
        read = await c.read_resource("steersync://collections")
        prompts = (await c.list_prompts()).prompts
        prompt = await c.get_prompt("explain-lint-finding", {"rule_id": "encoding-utf8"})
        return {
            "tools": tools,
            "listed": listed,
            "check": check,
            "resources": resources,
            "read": read,
            "prompts": prompts,
            "prompt": prompt,
        }

    got = session(revision, round_trip, deprecated=deprecated)
    assert {t.name for t in got["tools"]} == set(mcp_server.TOOL_SPECS)
    assert not got["listed"].is_error, got["listed"].content
    assert got["listed"].structured_content["workspace"] == str(in_project.resolve())
    assert not got["check"].is_error, got["check"].content
    assert got["check"].structured_content["supported"] is True
    assert "steersync://collections" in {str(r.uri) for r in got["resources"]}
    contents = got["read"].contents[0]
    assert isinstance(contents, mcp_types.TextResourceContents)
    assert "steering" in {c["name"] for c in json.loads(contents.text)["collections"]}
    assert "explain-lint-finding" in {p.name for p in got["prompts"]}
    message = got["prompt"].messages[0].content
    assert isinstance(message, mcp_types.TextContent)
    assert "encoding-utf8" in message.text
    assert deprecated.used == []  # no Sampling, Roots or Logging


@pytest.mark.parametrize("revision", REVISIONS)
def test_a_failing_tool_is_an_error_result_with_the_exit_code(
    revision: str, in_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del in_project
    monkeypatch.chdir(tmp_path)  # not a git repository
    result = session(revision, lambda c: c.call_tool("validate_kiro_config", {}))
    assert result.is_error
    assert "exit code" in text_of(result)
    assert "git repository" in text_of(result)


# --- a forced pull asks first and fails closed --------------------------------------------------


def answer(action: str, overwrite: bool = True) -> tuple[Elicitation, list[str]]:
    asked: list[str] = []

    async def respond(
        context: Any, params: mcp_types.ElicitRequestParams
    ) -> mcp_types.ElicitResult:
        del context
        asked.append(getattr(params, "message", ""))
        content = {"overwrite": overwrite} if action == "accept" else None
        return mcp_types.ElicitResult(action=action, content=content)  # type: ignore[arg-type]

    return respond, asked


def edited_steering(revision: str, project: Path) -> Path:
    """Pull, then edit a pulled file locally so that only a forced pull would overwrite it."""
    pulled = session(revision, lambda c: c.call_tool("pull_kiro_config", {}))
    assert not pulled.is_error, pulled.content
    path = project / ".kiro" / "steering" / "python.md"
    path.write_text("# Python\n\nMy local edit.\n", encoding="utf-8")
    return path


FORCE = {"force": True}


@pytest.mark.parametrize("revision", REVISIONS)
@pytest.mark.parametrize(
    ("action", "overwrite"),
    [("decline", True), ("cancel", True), ("accept", False), (None, True)],
    ids=["declined", "cancelled", "unticked", "cannot-elicit"],
)
def test_a_forced_pull_without_approval_changes_nothing(
    revision: str, action: str | None, overwrite: bool, in_project: Path
) -> None:
    path = edited_steering(revision, in_project)
    elicitation, asked = answer(action, overwrite) if action else (None, [])
    result = session(
        revision, lambda c: c.call_tool("pull_kiro_config", FORCE), elicitation=elicitation
    )
    assert result.is_error
    assert path.read_text(encoding="utf-8") == "# Python\n\nMy local edit.\n"
    if action is None:
        assert "confirm" in text_of(result)
    else:
        assert asked
        assert "Overwrite" in asked[0]


@pytest.mark.parametrize("revision", REVISIONS)
def test_a_forced_pull_overwrites_after_approval(revision: str, in_project: Path) -> None:
    path = edited_steering(revision, in_project)
    accept, asked = answer("accept")
    result = session(revision, lambda c: c.call_tool("pull_kiro_config", FORCE), elicitation=accept)
    assert not result.is_error, result.content
    assert len(asked) == 1
    assert "My local edit." not in path.read_text(encoding="utf-8")


# --- the 2025-11-25 handshake on the wire ---------------------------------------------------------


def test_raw_initialize_at_2025_11_25() -> None:
    """A client that only knows 2025-11-25, speaking plain JSON-RPC."""

    async def exchange() -> tuple[dict[str, Any], dict[str, Any]]:
        async with InMemoryTransport(mcp_server.build_server()) as (read, write):

            async def request(id_: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
                await write.send(
                    SessionMessage(
                        mcp_types.JSONRPCRequest(
                            jsonrpc="2.0", id=id_, method=method, params=params
                        )
                    )
                )
                incoming = await read.receive()
                assert isinstance(incoming, SessionMessage)
                reply = incoming.message
                assert isinstance(reply, mcp_types.JSONRPCResponse), reply
                assert reply.id == id_
                return reply.result

            initialized = await request(
                1,
                "initialize",
                {
                    "protocolVersion": LEGACY,
                    "capabilities": {},
                    "clientInfo": {"name": "raw-test-client", "version": "0"},
                },
            )
            await write.send(
                SessionMessage(
                    mcp_types.JSONRPCNotification(jsonrpc="2.0", method="notifications/initialized")
                )
            )
            tools = await request(2, "tools/list", {})
            return initialized, tools

    initialized, tools = asyncio.run(exchange())
    assert initialized["protocolVersion"] == LEGACY
    assert initialized["serverInfo"]["name"] == "steersync"
    assert {"tools", "resources", "prompts"} <= set(initialized["capabilities"])
    assert "logging" not in initialized["capabilities"]
    assert {t["name"] for t in tools["tools"]} == set(mcp_server.TOOL_SPECS)


# --- golden snapshot of tools/list ---------------------------------------------------------------


def snapshot(tools: list[mcp_types.Tool]) -> dict[str, Any]:
    """What a client relies on: names, titles, annotations and argument names, not wording."""
    return {
        tool.name: {
            "title": tool.title,
            "annotations": tool.annotations.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            if tool.annotations
            else None,
            "arguments": sorted(tool.input_schema.get("properties", {})),
            "required": sorted(tool.input_schema.get("required", [])),
            "output": sorted((tool.output_schema or {}).get("properties", {})),
        }
        for tool in sorted(tools, key=lambda t: t.name)
    }


def test_tools_list_matches_the_golden_snapshot() -> None:
    snapshots = {
        revision: snapshot(session(revision, lambda c: c.list_tools()).tools)
        for revision in REVISIONS
    }
    assert snapshots[LEGACY] == snapshots[MODERN]
    actual = snapshots[MODERN]
    if os.environ.get("STEERSYNC_UPDATE_GOLDEN") == "1":
        GOLDEN_TOOLS.write_text(json.dumps(actual, indent=2) + "\n", encoding="utf-8")
    expected = json.loads(GOLDEN_TOOLS.read_text("utf-8"))
    assert actual == expected, (
        "tools/list changed; if intended, regenerate with "
        "STEERSYNC_UPDATE_GOLDEN=1 uv run pytest tests/test_mcp_protocol.py and review the diff"
    )
