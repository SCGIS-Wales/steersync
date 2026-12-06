"""Parse a steersync proposal branch name back into its project, user and hash.

The inverse of ``gitops.build_branch_name``: the configured ``branch.template`` (default
``kiro-config/{project}/{user}``, one branch per project and user) is turned into a regular
expression. Project
slugs may contain slashes (``group/app``); users are lower case letters, digits and
dashes; the hash is ``branch.hash_length`` lower case hexadecimal characters. A hashed
template also accepts its stable ``{user}`` form (without ``{hash}`` and the separator
before it), and the stable default also accepts ``{user}-{hash}`` branches of older
versions. A global proposal uses the project ``global`` (see ``sync._propose``) and parses to
``scope="global"`` with no project.
"""

import re
from functools import cache

from steersync.ci.model import Proposal
from steersync.config import Config

GLOBAL_PROJECT = "global"  # the project name sync._propose gives a global proposal

_PLACEHOLDER = re.compile(r"\{(project|user|hash)\}")
_UNSAFE_REF_CHARS = re.compile(r"[^A-Za-z0-9._/-]+")  # as gitops.sanitise_ref replaces them
# gitops.slugify_component: lower case, never "." or ".." and no dot at either end.
_COMPONENT = r"[a-z0-9_-](?:[a-z0-9._-]*[a-z0-9_-])?"
_PROJECT = rf"(?P<project>{_COMPONENT}(?:/{_COMPONENT})*)"
_USER = r"(?P<user>[a-z0-9]+(?:-[a-z0-9]+)*)"
_HASH_SEPARATORS = "-_./"


def _literal(text: str) -> str:
    """A template literal as ``sanitise_ref`` leaves it (unsafe runs become dashes)."""
    return re.sub(r"/{2,}", "/", _UNSAFE_REF_CHARS.sub("-", text))


def stable_template(template: str) -> str:
    """The template without ``{hash}`` and one separator next to it.

    The separator after ``{hash}`` goes when there is one (``{hash}-{user}``), else the
    one before it when ``{hash}`` ends the template (``{user}-{hash}``).
    """
    index = template.find("{hash}")
    if index < 0:
        return template
    end = index + len("{hash}")
    if end < len(template) and template[end] in _HASH_SEPARATORS:
        return template[:index] + template[end + 1 :]
    if end == len(template) and index and template[index - 1] in _HASH_SEPARATORS:
        return template[: index - 1]
    return template[:index] + template[end:]


@cache
def _pattern(template: str, hash_length: int) -> re.Pattern[str]:
    """The regular expression of a template; ``sanitise_ref`` trims the ends of a name."""
    literals = [_literal(text) for text in _PLACEHOLDER.split(template)[::2]]
    literals[0], literals[-1] = literals[0].lstrip("-/."), literals[-1].rstrip("-/.")
    groups = {"project": _PROJECT, "user": _USER, "hash": f"(?P<hash>[0-9a-f]{{{hash_length}}})"}
    names = _PLACEHOLDER.findall(template)
    body = re.escape(literals[0]) + "".join(
        groups[name] + re.escape(literal) for name, literal in zip(names, literals[1:], strict=True)
    )
    return re.compile(body)


def _templates(template: str) -> tuple[str, ...]:
    """The hashed form first, so ``jdoe-0123abcd`` is user ``jdoe`` with a hash."""
    stable = stable_template(template)
    if stable == template:  # the stable default: older versions added "-{hash}"
        return (template + "-{hash}", template)
    return (template, stable)


def parse_proposal_branch(config: Config, name: str) -> Proposal | None:
    """The proposal ``name`` stands for, or ``None`` when it is not a proposal branch.

    The hashed form is tried first, so ``jdoe-0123abcd`` is user ``jdoe`` with a hash,
    not a stable branch of a user called ``jdoe-0123abcd``. A branch needs the whole
    template to match, and the template must hold ``{project}`` and ``{user}``; the
    default branch never matches.
    """
    if not name or name == config.remote.default_branch:
        return None
    for template in _templates(config.branch.template):
        if "{project}" not in template or "{user}" not in template:
            return None
        match = _pattern(template, config.branch.hash_length).fullmatch(name)
        if match is None:
            continue
        project = match.group("project")
        groups = match.groupdict()
        is_global = project == GLOBAL_PROJECT
        return Proposal(
            branch=name,
            scope="global" if is_global else "project",
            project=None if is_global else project,
            user=match.group("user"),
            content_hash=groups.get("hash"),
        )
    return None
