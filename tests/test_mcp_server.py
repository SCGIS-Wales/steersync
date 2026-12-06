"""The MCP server over the protocol, through the SDK's in-process client."""

import asyncio
import signal
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
import pytest
from mcp import Client
from mcp import types as mcp_types

from steersync import gitops, mcp_plans, mcp_server, mcp_tools
from steersync.errors import SteersyncError
from steersync.progress import Tick
from tests.conftest import PROJECT_SLUG

Elicitation = Callable[[Any, mcp_types.ElicitRequestParams], Awaitable[mcp_types.ElicitResult]]


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def call(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    elicitation: Elicitation | None = None,
    progress: list[tuple[float, float | None, str | None]] | None = None,
) -> mcp_types.CallToolResult:
    async def run() -> mcp_types.CallToolResult:
        async def on_progress(value: float, total: float | None, message: str | None) -> None:
            if progress is not None:
                progress.append((value, total, message))

        client = Client(mcp_server.build_server(), elicitation_callback=elicitation)  # type: ignore[arg-type]
        async with client:
            return await client.call_tool(
                name,
                arguments or {},
                progress_callback=on_progress if progress is not None else None,  # type: ignore[arg-type]
            )

    return asyncio.run(run())


def structured(result: mcp_types.CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content
    assert result.structured_content is not None
    content: dict[str, Any] = result.structured_content
    return content


def test_tools_are_typed_and_annotated() -> None:
    async def run() -> list[mcp_types.Tool]:
        async with Client(mcp_server.build_server()) as client:
            return (await client.list_tools()).tools

    tools = {tool.name: tool for tool in asyncio.run(run())}
    assert set(tools) == set(mcp_server.TOOL_SPECS)
    for tool in tools.values():
        assert tool.title
        assert tool.output_schema is not None, tool.name
        assert tool.annotations is not None
    assert tools["validate_kiro_config"].annotations.read_only_hint is True  # type: ignore[union-attr]
    assert tools["push_kiro_config"].annotations.read_only_hint is False  # type: ignore[union-attr]
    assert tools["pull_kiro_config"].annotations.idempotent_hint is True  # type: ignore[union-attr]
    pull_args = tools["pull_kiro_config"].input_schema["properties"]
    assert "approval" not in pull_args
    assert "ctx" not in pull_args
    assert "force" in pull_args
    assert pull_args["collections"]["description"].startswith("Limit to these collections")
    assert "ok" in tools["validate_kiro_config"].output_schema["properties"]  # type: ignore[index]
    assert set(mcp_server.READ_ONLY_TOOLS) >= {"doctor_kiro_config", "kiro_check"}


def test_tools_round_trip(in_project: Path) -> None:
    progress: list[tuple[float, float | None, str | None]] = []
    pulled = structured(call("pull_kiro_config", progress=progress))
    assert pulled["scopes"]["workspace"]["steering"]["plan"]["add"] == ["python.md"]
    assert progress[0][2] == "refreshing the central repository"
    assert progress[-1][2] is not None
    assert progress[-1][2].startswith("applied")
    assert progress[-1][:2] == (100, 100)
    (in_project / ".kiro" / "steering" / "api.md").write_text("# API\n\nRules.\n")
    diff = structured(call("diff_kiro_config", {"cwd": str(in_project)}))
    assert diff["project"] == PROJECT_SLUG
    assert diff["workspace"]["steering"]["add"] == ["api.md"]
    assert "global" in diff
    lint = structured(call("validate_kiro_config"))
    assert lint["ok"]
    assert lint["checked"] == 2
    pushed = structured(call("push_kiro_config", {"dry_run": True}))
    assert pushed["status"] == "dry-run"
    assert pushed["plan"]["add"] == ["steering/api.md"]
    assert "kiroignore" in pushed["collections"]
    push_progress: list[tuple[float, float | None, str | None]] = []
    done = structured(call("push_kiro_config", {"message": "via mcp"}, progress=push_progress))
    assert done["status"] == "pushed"
    values = [p[0] for p in push_progress]
    assert values == sorted(set(values))  # every notification grows, as the specification asks
    assert values[0] == 0
    assert push_progress[-1][:2] == (100, 100)
    assert push_progress[-1][2] == f"pushed {done['branch']}"
    collections = structured(call("list_kiro_collections"))
    assert collections["workspace"] == str(in_project.resolve())
    doctor = structured(call("doctor_kiro_config"))
    assert doctor["project"] == PROJECT_SLUG
    assert doctor["kiro"]["cli_path"] is None
    assert "steering" in doctor["directories"]
    assert structured(call("kiro_check"))["supported"] is True


def test_failures_are_error_results(
    in_project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("STEERSYNC_REMOTE", str(tmp_path / "missing.git"))
    (in_project / ".kiro" / "steering").mkdir(parents=True)
    (in_project / ".kiro" / "steering" / "x.md").write_text("# X\n")
    for name in ("pull_kiro_config", "diff_kiro_config", "push_kiro_config"):
        result = call(name)
        assert result.is_error, name
        assert result.content
    monkeypatch.chdir(tmp_path)
    result = call("validate_kiro_config")
    assert result.is_error
    text = result.content[0]
    assert isinstance(text, mcp_types.TextContent)
    assert "git repository" in text.text


def test_forced_pull_without_elicitation_needs_confirm(in_project: Path) -> None:
    refused = call("pull_kiro_config", {"force": True})
    assert refused.is_error
    assert "confirm" in str(refused.content)
    assert not call("pull_kiro_config", {"force": True, "dry_run": True}).is_error
    assert not call("pull_kiro_config", {"force": True, "confirm": True}).is_error


def elicit(action: str, overwrite: bool = True) -> tuple[Elicitation, list[str]]:
    asked: list[str] = []

    async def answer(context: Any, params: mcp_types.ElicitRequestParams) -> mcp_types.ElicitResult:
        del context
        asked.append(getattr(params, "message", ""))
        content = {"overwrite": overwrite} if action == "accept" else None
        return mcp_types.ElicitResult(action=action, content=content)  # type: ignore[arg-type]

    return answer, asked


def test_forced_pull_asks_through_elicitation(in_project: Path) -> None:
    accept, asked = elicit("accept")
    assert not call("pull_kiro_config", {"force": True}, elicitation=accept).is_error
    assert "Overwrite" in asked[0]
    unticked, _ = elicit("accept", overwrite=False)
    assert call("pull_kiro_config", {"force": True}, elicitation=unticked).is_error
    decline, asked_again = elicit("decline")
    assert call("pull_kiro_config", {"force": True}, elicitation=decline).is_error
    assert asked_again
    confirmed, never = elicit("accept")
    assert not call(
        "pull_kiro_config", {"force": True, "confirm": True}, elicitation=confirmed
    ).is_error
    assert never == []


PULL = {"refresh": 60, "apply": 40}


def test_progress_bridge_never_fails_the_operation() -> None:
    class Broken:
        async def report_progress(self, *_: object) -> None:
            raise RuntimeError("client went away")

    report = mcp_server._progress_bridge(Broken(), PULL, {})  # type: ignore[arg-type]
    report(Tick("refresh", None, "outside a worker thread"))  # no event loop: swallowed


def test_progress_bridge_reports_percentages_of_100() -> None:
    sent: list[tuple[float, float | None, str | None]] = []

    class Recording:
        async def report_progress(
            self, progress: float, total: float | None = None, message: str | None = None
        ) -> None:
            sent.append((progress, total, message))

    async def run() -> None:
        report = mcp_server._progress_bridge(Recording(), PULL, {})  # type: ignore[arg-type]

        def work() -> None:
            report(Tick("refresh", 0.5, "receiving objects"))
            report(Tick("refresh", 0.5, "receiving objects"))  # no growth: not sent
            report(Tick("apply", 1.0, "applied 1 change(s)"))

        await anyio.to_thread.run_sync(work)

    asyncio.run(run())
    assert sent == [(30, 100, "receiving objects"), (100, 100, "applied 1 change(s)")]


def test_tool_logic_without_the_protocol(in_project: Path) -> None:
    report = mcp_tools.pull(dry_run=True)
    assert report.dry_run
    assert report.scopes["workspace"]["steering"].written == []


def test_unexpanded_placeholders_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kiro passes ${VAR} through literally when the variable is unset or not approved."""
    environ = {
        "STEERSYNC_REMOTE": "${STEERSYNC_REMOTE}",
        "GITLAB_TOKEN": " ${GITLAB_TOKEN} ",
        "HTTPS_PROXY": "http://proxy:3128",
        "NOTE": "costs ${AMOUNT} today",
        "PATH": "/usr/bin",
    }
    assert sorted(mcp_server.drop_unexpanded_placeholders(environ)) == [
        "GITLAB_TOKEN",
        "STEERSYNC_REMOTE",
    ]
    assert environ == {
        "HTTPS_PROXY": "http://proxy:3128",
        "NOTE": "costs ${AMOUNT} today",
        "PATH": "/usr/bin",
    }


def test_serve_drops_placeholders_before_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    class Fake:
        def run(self, transport: str) -> None:
            started.append(transport)

    monkeypatch.setenv("STEERSYNC_REMOTE", "${STEERSYNC_REMOTE}")
    monkeypatch.setattr(mcp_server, "build_server", Fake)
    mcp_server.serve()
    assert started == ["stdio"]
    import os

    assert "STEERSYNC_REMOTE" not in os.environ


def test_fleet_status_tool(in_project: Path) -> None:
    assert structured(call("pull_kiro_config"))["commit"]
    document = structured(call("fleet_status"))
    assert any(r["path"] == str(in_project.resolve()) for r in document["repositories"])
    assert document["remotes"][0]["offline"] is False


# --- error boundary, time budget, one writer per repository ------------------------------


def test_unexpected_error_is_a_tool_error(
    in_project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise ValueError("boom")

    monkeypatch.setattr(mcp_tools, "diff", broken)
    result = call("diff_kiro_config", {"cwd": str(in_project)})
    assert result.is_error
    assert "unexpected ValueError: boom" in str(result.content)
    assert any(r.exc_info for r in caplog.records)  # the traceback goes to the log


def test_a_tool_past_its_budget_fails_and_ends_its_git(
    in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended: list[threading.Event | None] = []
    released = threading.Event()

    def stuck(*args: object, **kwargs: object) -> None:
        released.wait(10)

    def terminate(stop: threading.Event | None = None) -> int:
        ended.append(stop)
        released.set()
        return 1

    monkeypatch.setattr(mcp_tools, "diff", stuck)
    monkeypatch.setattr(mcp_server, "_budget_seconds", lambda: 0.2)
    monkeypatch.setattr(mcp_server, "MCP_GRACE_SECONDS", 0)
    monkeypatch.setattr(gitops, "terminate_running", terminate)
    result = call("diff_kiro_config")
    assert result.is_error
    assert "did not finish within 0 s; run diff_kiro_config" in str(result.content)
    assert len(ended) == 1
    assert isinstance(ended[0], threading.Event)


def test_a_cancelled_call_ends_its_git(monkeypatch: pytest.MonkeyPatch) -> None:
    ended: list[threading.Event | None] = []
    released = threading.Event()

    def terminate(stop: threading.Event | None = None) -> int:
        ended.append(stop)
        released.set()
        return 0

    monkeypatch.setattr(gitops, "terminate_running", terminate)

    async def scenario() -> None:
        with anyio.move_on_after(0.2):
            await mcp_server._run(lambda: released.wait(10))

    asyncio.run(scenario())
    assert len(ended) == 1
    assert ended[0] is not None


def test_budget_comes_from_the_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("mcp:\n  tool_budget_seconds: 42\n", encoding="utf-8")
    monkeypatch.setenv("STEERSYNC_CONFIG", str(path))
    assert mcp_server._budget_seconds() == 42
    path.write_text("mcp: [broken\n", encoding="utf-8")
    assert mcp_server._budget_seconds() == 150


def _push_report() -> mcp_tools.PushReport:
    return mcp_tools.PushReport(
        status="dry-run",
        project=PROJECT_SLUG,
        collections=[],
        branch=None,
        commit=None,
        message="",
        merge_request=None,
        merge_request_note="",
        existing_branches=[],
        plan=mcp_tools.PlanSummary(),
    )


def _concurrently(calls: list[tuple[str, dict[str, Any]]]) -> list[mcp_types.CallToolResult]:
    async def scenario() -> list[mcp_types.CallToolResult]:
        results: list[mcp_types.CallToolResult] = []
        async with Client(mcp_server.build_server()) as client:

            async def one(name: str, arguments: dict[str, Any]) -> None:
                results.append(await client.call_tool(name, arguments))

            async with anyio.create_task_group() as group:
                for name, arguments in calls:
                    group.start_soon(one, name, arguments)
        return results

    return asyncio.run(scenario())


def test_writes_to_one_repository_run_one_after_another(
    in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    def slow_push(cwd: str | None = None, **kwargs: object) -> mcp_tools.PushReport:
        order.append("start")
        time.sleep(0.2)
        order.append("end")
        return _push_report()

    monkeypatch.setattr(mcp_tools, "push", slow_push)
    same = {"cwd": str(in_project)}
    results = _concurrently([("push_kiro_config", same), ("push_kiro_config", same)])
    assert not any(r.is_error for r in results)
    assert order == ["start", "end", "start", "end"]


def test_other_repositories_do_not_wait(
    in_project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    order: list[str] = []
    both = threading.Barrier(2, timeout=5)

    def meeting_push(cwd: str | None = None, **kwargs: object) -> mcp_tools.PushReport:
        order.append("start")
        both.wait()  # breaks unless the other call runs at the same time
        order.append("end")
        return _push_report()

    monkeypatch.setattr(mcp_tools, "push", meeting_push)
    other = tmp_path / "other"
    other.mkdir()
    results = _concurrently(
        [("push_kiro_config", {"cwd": str(in_project)}), ("push_kiro_config", {"cwd": str(other)})]
    )
    assert not any(r.is_error for r in results)
    assert order == ["start", "start", "end", "end"]


def test_a_waiting_call_that_was_stopped_never_runs() -> None:
    stop = threading.Event()
    lock = mcp_server._write_lock("test-key")
    ran: list[bool] = []
    errors: list[BaseException] = []

    def waiter() -> None:
        try:
            mcp_server._guarded(lambda: ran.append(True), stop, "test-key")
        except SteersyncError as exc:
            errors.append(exc)

    with lock:
        thread = threading.Thread(target=waiter)
        thread.start()
        stop.set()
        thread.join(5)
    assert ran == []
    assert "cancelled" in str(errors[0])
    with pytest.raises(SteersyncError, match="cancelled"):
        mcp_server._guarded(lambda: ran.append(True), stop, "test-key")
    assert ran == []


def test_plan_lock_keys(in_project: Path) -> None:
    assert mcp_plans.lock_key("unknown") == str(in_project.resolve())
    mcp_plans._PLANS["fleet-id"] = ("fleet", {"action": "push"})
    mcp_plans._PLANS["setup-id"] = ("setup", {"cwd": str(in_project)})
    mcp_plans._FIXES["fix-id"] = {"cwd": str(in_project / ".kiro")}
    try:
        assert mcp_plans.lock_key("fleet-id") == "*"
        assert mcp_plans.lock_key("setup-id") == str(in_project.resolve())
        assert mcp_plans.lock_key("fix-id") == str((in_project / ".kiro").resolve())
    finally:
        del mcp_plans._PLANS["fleet-id"], mcp_plans._PLANS["setup-id"], mcp_plans._FIXES["fix-id"]


def test_serve_ends_running_git_when_it_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    ended: list[str] = []

    class Failing:
        def run(self, transport: str) -> None:
            raise RuntimeError(f"{transport} broke")

    def terminate(stop: threading.Event | None = None) -> int:
        ended.append("all" if stop is None else "one")
        return 0

    monkeypatch.setattr(mcp_server, "build_server", Failing)
    monkeypatch.setattr(gitops, "terminate_running", terminate)
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(RuntimeError):
        mcp_server.serve()
    assert ended == ["all"]
    assert signal.getsignal(signal.SIGTERM) == before


def test_sigterm_ends_running_git_then_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    ended: list[str] = []

    def terminate(stop: threading.Event | None = None) -> int:
        ended.append("all" if stop is None else "one")
        return 0

    monkeypatch.setattr(gitops, "terminate_running", terminate)
    with pytest.raises(SystemExit) as exit_info:
        mcp_server._on_terminate(signal.SIGTERM, None)
    assert exit_info.value.code == 128 + signal.SIGTERM
    assert ended == ["all"]
