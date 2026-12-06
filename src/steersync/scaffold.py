"""Templates for ``steersync new``: a Kiro file that passes ``steersync lint`` as written.

Pure functions: a kind, a name and a few options in, the files to write out (paths
relative to the kind's collection directory). Nothing here touches the disk.
"""

import json
import re
from typing import Literal, NamedTuple, get_args

from steersync.errors import ConfigError
from steersync.steering import INCLUSION_MODES, validate_relative_path

Kind = Literal["steering", "skill", "agent", "hook", "prompt"]
KINDS: tuple[str, ...] = get_args(Kind)
# The collection each kind belongs to (default_config.yaml).
COLLECTION: dict[str, str] = {
    "steering": "steering",
    "skill": "skills",
    "agent": "agents",
    "hook": "hooks",
    "prompt": "prompts",
}
DEFAULT_INCLUSION = "manual"
DEFAULT_HOOK_TRIGGER = "Stop"
# Agent Skills names: lowercase letters, digits and single hyphens, at most 64 characters.
NAME_MAX_CHARS = 64
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class ScaffoldError(ConfigError):
    """The name or the options cannot make a valid file (exit 2)."""


class ScaffoldOptions(NamedTuple):
    inclusion: str = DEFAULT_INCLUSION
    patterns: tuple[str, ...] = ()
    description: str | None = None
    trigger: str = DEFAULT_HOOK_TRIGGER


class ScaffoldFile(NamedTuple):
    relative: str  # relative to the collection directory
    content: bytes


def validate_name(name: str) -> str:
    """A kebab case name that is also a safe single path segment."""
    if not _NAME_RE.match(name) or len(name) > NAME_MAX_CHARS:
        msg = (
            f"invalid name {name!r}: use lowercase letters, digits and single hyphens, "
            f"at most {NAME_MAX_CHARS} characters (for example api-conventions)"
        )
        raise ScaffoldError(msg)
    return validate_relative_path(name)


def title(name: str) -> str:
    """``api-conventions`` -> ``Api conventions``."""
    words = name.split("-")
    return " ".join([words[0].capitalize(), *words[1:]])


def default_description(kind: str, name: str) -> str:
    """The "what and when" template: what the file covers, then when to use it."""
    subject = title(name).lower()
    match kind:
        case "skill":
            return f"Steps and checks for {subject}. Use when the task involves {subject}."
        case "agent":
            return f"An agent for {subject}. Use when the work is about {subject}."
        case _:
            return f"Rules for {subject}. Use when working on {subject}."


def _quoted(value: str) -> str:
    """A YAML scalar that never changes meaning: a JSON string is valid YAML."""
    return json.dumps(value, ensure_ascii=False)


def _front_matter(lines: list[str]) -> str:
    return "---\n" + "".join(f"{line}\n" for line in lines) + "---\n\n"


def _steering(name: str, options: ScaffoldOptions) -> list[ScaffoldFile]:
    if options.inclusion not in INCLUSION_MODES:
        msg = f"inclusion must be one of {', '.join(INCLUSION_MODES)}; got {options.inclusion!r}"
        raise ScaffoldError(msg)
    lines = [f"inclusion: {options.inclusion}"]
    if options.inclusion == "fileMatch":
        patterns = [p.strip() for p in options.patterns if p.strip()]
        if not patterns:
            msg = "inclusion fileMatch needs at least one --pattern, for example 'src/**/*.py'"
            raise ScaffoldError(msg)
        lines.append("fileMatchPattern: [" + ", ".join(_quoted(p) for p in patterns) + "]")
    if options.inclusion == "auto":
        description = options.description or default_description("steering", name)
        lines.extend((f"name: {name}", f"description: {_quoted(description)}"))
    body = (
        f"# {title(name)}\n\n"
        "State in one sentence what this steering covers and why it matters.\n\n"
        "## Rules\n\n"
        "- Write one rule per line, with the reason after a comma.\n"
        "- Keep each rule short and testable.\n\n"
        "## Examples\n\n"
        "Do:\n\n"
        "```text\n"
        "Show the preferred way here.\n"
        "```\n\n"
        "Avoid:\n\n"
        "```text\n"
        "Show the way to avoid here.\n"
        "```\n"
    )
    return [ScaffoldFile(f"{name}.md", (_front_matter(lines) + body).encode())]


def _skill(name: str, options: ScaffoldOptions) -> list[ScaffoldFile]:
    description = options.description or default_description("skill", name)
    subject = title(name).lower()
    skill = _front_matter([f"name: {name}", f"description: {_quoted(description)}"]) + (
        f"# {title(name)}\n\n"
        "## Instructions\n\n"
        "1. Describe the first step.\n"
        "2. Describe the next step.\n"
        "3. Say how to check the result.\n\n"
        "## References\n\n"
        "Put long material in a references folder beside this file and link it here, "
        "so it loads only when needed.\n"
    )
    triggers = {
        "should_trigger": [
            f"Help me with {subject}.",
            f"How do I get started with {subject}?",
            f"Check my {subject} work.",
        ],
        "should_not_trigger": [
            "What is the weather today?",
            "Rename this variable.",
            "Summarise this email.",
        ],
    }
    return [
        ScaffoldFile(f"{name}/SKILL.md", skill.encode()),
        ScaffoldFile(
            f"{name}/evals/triggers.json", (json.dumps(triggers, indent=2) + "\n").encode()
        ),
    ]


def _agent(name: str, options: ScaffoldOptions) -> list[ScaffoldFile]:
    description = options.description or default_description("agent", name)
    text = _front_matter(
        [f"name: {name}", f"description: {_quoted(description)}", 'tools: ["read"]']
    ) + (
        f"# {title(name)}\n\n"
        "You are an agent for this team. Describe the role, the steps to follow and what "
        "a good answer looks like.\n\n"
        "Add tools to the front matter only when the agent needs them.\n"
    )
    return [ScaffoldFile(f"{name}.md", text.encode())]


def _hook(name: str, options: ScaffoldOptions) -> list[ScaffoldFile]:
    data = {
        "version": "v1",
        "hooks": [
            {
                "name": name,
                "trigger": options.trigger,
                "action": {"type": "command", "command": f"echo 'replace with the {name} command'"},
            }
        ],
    }
    return [ScaffoldFile(f"{name}.json", (json.dumps(data, indent=2) + "\n").encode())]


def _prompt(name: str, _options: ScaffoldOptions) -> list[ScaffoldFile]:
    text = (
        f"# {title(name)}\n\n"
        "Describe the task this prompt asks for, the input it expects and the answer "
        "you want back.\n"
    )
    return [ScaffoldFile(f"{name}.md", text.encode())]


_BUILDERS = {
    "steering": _steering,
    "skill": _skill,
    "agent": _agent,
    "hook": _hook,
    "prompt": _prompt,
}


def scaffold(kind: str, name: str, options: ScaffoldOptions | None = None) -> list[ScaffoldFile]:
    """The files of a new ``kind`` called ``name``; the first one is the file to edit."""
    if kind not in _BUILDERS:
        msg = f"unknown kind {kind!r}; choose one of {', '.join(KINDS)}"
        raise ScaffoldError(msg)
    return _BUILDERS[kind](validate_name(name), options or ScaffoldOptions())
