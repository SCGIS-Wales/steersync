"""Read only MCP resources and prompts of the steersync server.

Resources carry data an agent reads without spending a tool call; prompts surface as
slash commands in clients. The data functions here return plain JSON text and do not
import the ``mcp`` package; :func:`register` adds them to a server.

* ``steersync://collections``: the collection table (as ``list_kiro_collections``);
* ``steersync://status``: the status of the server's directory (as ``diff_kiro_config``,
  which refreshes the central cache and falls back to the cached copy when offline);
* ``steersync://rules``: lint rule ids with severity, summary and fix ids;
* ``steersync://effective/{collection}{?cwd}``: the files of one collection in effect
  in the workspace and on this machine, and whether each differs from the central copy.
"""

import importlib
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from steersync import sync
from steersync.mcp_tools import _Report, diff, list_collections, load
from steersync.paths import global_collection_dir, workspace_collection_dir
from steersync.steering import ChangePlan, FileSpec, snapshot_directory

if TYPE_CHECKING:
    from mcp.server import MCPServer

JSON = "application/json"
# Runs blocking work off the event loop; failures raise the given error type.
Runner = Callable[[Callable[[], str]], Awaitable[str]]

State = Literal["same", "differs", "local-only", "unknown"]


class EffectiveFile(_Report):
    path: str = Field(description="File on disk")
    relative: str = Field(description="Path inside the collection directory")
    scope: Literal["workspace", "global"]
    state: State = Field(
        description="same or differs from the central copy, local-only when the central "
        "repository has none, unknown when the workspace has no project to compare with"
    )


class EffectiveReport(_Report):
    collection: str
    workspace: str | None
    remote_commit: str | None
    files: list[EffectiveFile]


def collections_json(cwd: str | None = None) -> str:
    return list_collections(cwd).model_dump_json()


def status_json(cwd: str | None = None) -> str:
    return diff(cwd).model_dump_json(by_alias=True)


def rule_summaries() -> list[dict[str, Any]]:
    """Every lint rule id with its severity, summary and fix ids, from :mod:`steersync.rule_docs`.

    Ids built at run time (``forbidden-``, ``markdown-``) are listed as their prefix with a
    trailing ``*``. The module is imported lazily; without it the list is empty.
    """
    try:
        module: Any = importlib.import_module("steersync.rule_docs")
    except ImportError:
        return []
    rules: list[dict[str, Any]] = []
    for table, suffix in (("RULES", ""), ("PREFIX_RULES", "*")):
        catalogue: Any = getattr(module, table, None)
        if not isinstance(catalogue, dict):
            continue
        rules += [
            {
                "id": f"{rule}{suffix}",
                "severity": str(getattr(doc, "severity", "")),
                "summary": str(getattr(doc, "summary", "")),
                "fixes": [str(f) for f in getattr(doc, "fixes", ())],
            }
            for rule, doc in sorted(catalogue.items())
        ]
    return rules


def rules_json() -> str:
    return json.dumps({"rules": rule_summaries()})


def _workspace_states(plan: ChangePlan) -> dict[str, State]:
    """Workspace plans run local -> central: add is local only, update differs."""
    states: dict[str, State] = dict.fromkeys(plan.unchanged, "same")
    states.update(dict.fromkeys(plan.update, "differs"))
    states.update(dict.fromkeys(plan.add, "local-only"))
    return states


def _global_states(plan: ChangePlan) -> dict[str, State]:
    """Global plans run central -> local: add is not here yet, delete was removed upstream."""
    states: dict[str, State] = dict.fromkeys(plan.unchanged, "same")
    states.update(dict.fromkeys((*plan.update, *plan.conflict, *plan.delete), "differs"))
    states.update(dict.fromkeys(plan.local_only, "local-only"))
    return states


def _files(
    target: Path, scope: Literal["workspace", "global"], states: dict[str, State]
) -> list[EffectiveFile]:
    return [
        EffectiveFile(path=str(target / rel), relative=rel, scope=scope, state=state)
        for rel, state in sorted(states.items())
    ]


def effective(collection: str, cwd: str | None = None) -> EffectiveReport:
    config, root = load(cwd)
    selected = config.select_collections([collection])[collection]
    result = sync.status(config, workspace_root=root, run_lint=False, collections=[collection])
    files: list[EffectiveFile] = []
    if root is not None and (target := workspace_collection_dir(selected, root)) is not None:
        states: dict[str, State]
        plan = (result.workspace or {}).get(collection)
        if plan is not None:
            states = _workspace_states(plan)
        else:
            spec = FileSpec(selected.include, selected.exclude, selected.max_depth)
            states = dict.fromkeys(snapshot_directory(target, spec), "unknown")
        files += _files(target, "workspace", states)
    glob = global_collection_dir(selected, os.environ)
    if glob is not None and (plan := result.global_.get(collection)) is not None:
        files += _files(glob, "global", _global_states(plan))
    return EffectiveReport(
        collection=collection,
        workspace=str(root) if root else None,
        remote_commit=result.remote_commit,
        files=files,
    )


def effective_json(collection: str, cwd: str | None = None) -> str:
    return effective(collection, cwd).model_dump_json()


# --- prompts -------------------------------------------------------------------------------

REVIEW_STEERING = """\
Review the Kiro steering file {path}.
1. Read the file.
2. Call validate_kiro_config with collections=["steering"] and report every finding for \
this file (rule, line, message).
3. Review it against Kiro steering practice: front matter "inclusion" fits the content \
(always only for rules every chat needs, fileMatch with a narrow fileMatchPattern, manual \
for reference material); one topic per file; short imperative rules with the reason; \
concrete examples; no secrets, no copies of code or docs that drift; links with #[[file:...]] \
instead of pasted content.
4. Propose the edits as a diff and ask before writing. For a finding you cannot explain, \
read steersync://rules."""

CREATE_SKILL = """\
Create the Kiro skill "{name}" in .kiro/skills/{name}/SKILL.md. Purpose: {purpose}
1. Write front matter with name: {name} and a description that says what the skill does \
and when to use it, in one or two sentences with the words a user would type.
2. Write the body: when to use it, the steps, inputs and outputs, and one worked example. \
Keep it short; put long reference material in files next to SKILL.md and link them.
3. Call validate_kiro_config with collections=["skills"] and fix every error and warning \
for this skill.
4. Show the user the file; push_kiro_config only when they ask to share it."""

EXPLAIN_LINT_FINDING = """\
Explain the steersync lint finding {rule_id}.
1. Read the resource steersync://rules and find {rule_id}; quote its summary.
2. Explain in plain words what the rule checks, why it matters for Kiro, and how to fix \
a file that breaks it, with a short before and after example.
3. If its "fixes" list is not empty, say that propose_fixes (`steersync lint --fix` in a \
terminal) can fix it; otherwise give the manual fix."""


def review_steering(
    path: Annotated[str, Field(description="Steering file, e.g. .kiro/steering/api.md")],
) -> str:
    return REVIEW_STEERING.format(path=path)


def create_skill(
    name: Annotated[str, Field(description="Skill name in kebab-case, e.g. release-notes")],
    purpose: Annotated[str, Field(description="What the skill is for, in one sentence")],
) -> str:
    return CREATE_SKILL.format(name=name, purpose=purpose)


def explain_lint_finding(
    rule_id: Annotated[str, Field(description="Lint rule id from a finding, e.g. encoding-utf8")],
) -> str:
    return EXPLAIN_LINT_FINDING.format(rule_id=rule_id)


PROMPTS: dict[str, tuple[Callable[..., str], str, str]] = {
    "review-steering": (
        review_steering,
        "Review steering file",
        "Read a steering file, validate it and review it against Kiro steering practice.",
    ),
    "create-skill": (
        create_skill,
        "Create skill",
        "Write a SKILL.md with a what and when description, then validate it.",
    ),
    "explain-lint-finding": (
        explain_lint_finding,
        "Explain lint finding",
        "Explain a steersync lint rule from steersync://rules and how to fix it.",
    ),
}


def register(server: MCPServer, run: Runner) -> None:
    """Add the resources and prompts to ``server``; ``run`` executes blocking reads."""
    from mcp.server.mcpserver import ResourceSecurity  # noqa: PLC0415

    # cwd is a project directory, absolute like the tools' cwd argument.
    security = ResourceSecurity(exempt_params={"cwd"})

    def resource(uri: str, name: str, title: str, description: str) -> Callable[[Any], Any]:
        return server.resource(
            uri, name=name, title=title, description=description, mime_type=JSON, security=security
        )

    @resource(
        "steersync://collections",
        "collections",
        "Synced collections",
        "The kinds of Kiro content steersync syncs and their directories (JSON).",
    )
    async def read_collections() -> str:
        return await run(collections_json)

    @resource(
        "steersync://status",
        "status",
        "Sync status",
        "How the Kiro configuration of the server's directory differs from the central "
        "repository, and open proposals (JSON, as diff_kiro_config).",
    )
    async def read_status() -> str:
        return await run(status_json)

    @resource(
        "steersync://rules",
        "rules",
        "Lint rules",
        "Every steersync lint rule id with its severity, summary and fix ids (JSON).",
    )
    async def read_rules() -> str:
        return await run(rules_json)

    @resource(
        "steersync://effective/{collection}{?cwd}",
        "effective",
        "Files in effect",
        "The files of one collection in effect in the workspace and on this machine, each "
        "with its scope and whether it differs from the central copy (JSON). cwd selects "
        "the project directory (default: the server's directory).",
    )
    async def read_effective(collection: str, cwd: str | None = None) -> str:
        return await run(lambda: effective_json(collection, cwd))

    for name, (func, title, description) in PROMPTS.items():
        server.prompt(name=name, title=title, description=description)(func)
