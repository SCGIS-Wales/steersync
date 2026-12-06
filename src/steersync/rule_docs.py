"""The catalogue behind ``steersync explain``: every lint rule, fix and exit code.

Each lint rule id that a profile can report has one :class:`RuleDoc`. Ids built at run
time (``forbidden-<pattern id>``, ``markdown-<pymarkdown rule>``) have one prefix entry.
``tests/test_rule_docs.py`` scans the rule modules for every id they emit, so a new rule
cannot ship without its entry here. The rationale follows docs/validation.md and
docs/lint.md; a rule's ``fixes`` name the ``lint --fix`` fixers that repair it, and their
class (safe, unsafe) comes from the default ``lint.fix.safety``.
"""

import difflib
from typing import NamedTuple

from steersync.config import FixConfig
from steersync.fixes.model import Fixer, Safety
from steersync.fixes.registry import ALL_FIXERS, safety_of


class RuleDoc(NamedTuple):
    id: str
    severity: str  # the usual severity; some rules report more than one
    summary: str
    rationale: str
    bad: str
    good: str
    fixes: tuple[str, ...] = ()


class FixDoc(NamedTuple):
    id: str
    safety: Safety
    summary: str


class ExitCodeDoc(NamedTuple):
    code: int
    name: str
    meaning: str
    next_step: str


def _rule(
    rule_id: str,
    severity: str,
    summary: str,
    rationale: str,
    bad: str,
    good: str,
    fixes: tuple[str, ...] = (),
) -> tuple[str, RuleDoc]:
    return rule_id, RuleDoc(rule_id, severity, summary, rationale, bad, good, fixes)


_FM_AUTO = "---\ninclusion: auto\nname: api-design\ndescription: Use when designing REST APIs\n---"

RULES: dict[str, RuleDoc] = dict(
    [
        # --- common to every profile ---------------------------------------------------
        _rule(
            "encoding-utf8",
            "error",
            "A text file is not valid UTF-8 or contains NUL bytes.",
            "Kiro reads steering and configuration as UTF-8 text; a binary or mis-encoded file "
            "cannot be checked or loaded.",
            "a file saved as UTF-16 or Latin-1",
            "the same file saved as UTF-8",
        ),
        _rule(
            "json-syntax",
            "error",
            "The file is not valid JSON.",
            "Kiro cannot read an agent, hook or settings file that does not parse.",
            '{"name": "reviewer",}',
            '{"name": "reviewer"}',
        ),
        _rule(
            "yaml-syntax",
            "error",
            "The file is not valid YAML.",
            "A workflow recipe or REVIEW_RULES.yaml that does not parse is not read.",
            "steps: [a, b",
            "steps: [a, b]",
        ),
        _rule(
            "require-h1",
            "warning",
            "The document has no level one heading.",
            "A level one heading names the document for readers and for the model; it is a "
            "style rule.",
            "Use ruff for formatting.",
            "# Python\n\nUse ruff for formatting.",
        ),
        _rule(
            "markdown-scan",
            "warning",
            "PyMarkdown could not scan the document.",
            "The Markdown style rules were skipped for this file; the message has the reason.",
            "a document PyMarkdown fails to parse",
            "a document PyMarkdown can scan",
        ),
        _rule(
            "ref-syntax",
            "error",
            "A #[[file:...]] or #[[folder:...]] reference is malformed.",
            "Kiro cannot resolve an empty path, a folder with a line range or an empty range.",
            "#[[file:]]",
            "#[[file:docs/api.md]]",
        ),
        _rule(
            "ref-unresolved",
            "error",
            "A #[[file:...]] or #[[folder:...]] reference points to nothing.",
            "The target is missing, outside its base, or the line range is past the end of the "
            "file. Workspace steering resolves from the workspace root, global steering from "
            "~/.kiro/steering, AGENTS.md from its folder.",
            "#[[file:docs/removed.md]]",
            "#[[file:docs/api.md]]",
        ),
        # --- steering front matter -----------------------------------------------------
        _rule(
            "fm-position",
            "error",
            "Front matter is not the first content of the file.",
            "Kiro reads front matter only at the very start: a byte order mark, a blank line or "
            "a space before --- turns it into body text.",
            "\n---\ninclusion: always\n---",
            "---\ninclusion: always\n---",
            ("file-bom", "fm-leading-blank"),
        ),
        _rule(
            "fm-yaml",
            "error",
            "Front matter is not valid YAML or not a mapping.",
            "Kiro cannot read invalid front matter. A value containing ': ' or starting with * "
            "must be quoted.",
            "---\nfileMatchPattern: **/*.py\n---",
            '---\nfileMatchPattern: "**/*.py"\n---',
            ("fm-quote-glob",),
        ),
        _rule(
            "fm-inclusion",
            "error",
            "inclusion is not always, fileMatch, manual or auto.",
            "Kiro knows only these four modes, in this exact case.",
            "---\ninclusion: Always\n---",
            "---\ninclusion: always\n---",
            ("fm-inclusion-case", "fm-inclusion-typo"),
        ),
        _rule(
            "fm-filematch-required",
            "error",
            "inclusion: fileMatch has no fileMatchPattern.",
            "A fileMatch file needs a glob to match against; without it the file never loads.",
            "---\ninclusion: fileMatch\n---",
            '---\ninclusion: fileMatch\nfileMatchPattern: "**/*.py"\n---',
            ("fm-key-case",),
        ),
        _rule(
            "fm-filematch-type",
            "error",
            "fileMatchPattern is not a glob string or a list of globs.",
            "Kiro reads a string or a list of strings.",
            "fileMatchPattern: 3",
            'fileMatchPattern: ["**/*.ts", "**/*.tsx"]',
        ),
        _rule(
            "fm-filematch-comma",
            "error",
            "fileMatchPattern is a comma separated string.",
            "A comma separated string never matches and Kiro does not warn (kirodotdev/Kiro"
            "#11095); write a YAML list.",
            'fileMatchPattern: "**/*.ts, **/*.tsx"',
            'fileMatchPattern: ["**/*.ts", "**/*.tsx"]',
            ("fm-filematch-comma",),
        ),
        _rule(
            "fm-filematch-relative",
            "warning",
            "fileMatchPattern starts with / or ./.",
            "Patterns are relative to the workspace root.",
            'fileMatchPattern: "./src/**/*.py"',
            'fileMatchPattern: "src/**/*.py"',
        ),
        _rule(
            "fm-filematch-unused",
            "warning",
            "fileMatchPattern is set but inclusion is not fileMatch.",
            "fileMatchPattern only applies to inclusion: fileMatch, so it does nothing here.",
            '---\ninclusion: manual\nfileMatchPattern: "*"\n---',
            "---\ninclusion: manual\n---",
        ),
        _rule(
            "fm-auto-fields",
            "error",
            "inclusion: auto lacks name or description.",
            "Kiro loads only the name and description of an auto file until the model judges "
            "it relevant (it is not vector search), so both are required.",
            "---\ninclusion: auto\n---",
            _FM_AUTO,
            ("fm-auto-name",),
        ),
        _rule(
            "fm-unknown-key",
            "warning",
            "A top level front matter key that Kiro does not read.",
            "Only Kiro keys and metadata belong at the top; move other keys under metadata, "
            "to the sidecar, or allow them in lint.frontmatter.allowed_extra_keys.",
            "---\ninclusion: always\nowner: platform\n---",
            "---\ninclusion: always\nmetadata:\n  owner: platform\n---",
            ("fm-key-case", "fm-move-to-metadata"),
        ),
        _rule(
            "fm-metadata",
            "warning",
            "The metadata map, or the sidecar, breaks lint.frontmatter.metadata_fields.",
            "metadata holds strings only and is checked against the configured fields (owner, "
            "tags, references, review-by, verified-on, status, version), including a review-by "
            "date that has passed. Errors for a wrong shape, warnings otherwise.",
            "metadata:\n  review-by: 2020-01-01",
            'metadata:\n  review-by: "2027-01-01"',
        ),
        _rule(
            "fm-knowledge-in-steering",
            "error",
            "A knowledge note sits in steering without inclusion.",
            "Knowledge note keys (title, domain, verified_on, sources, relations) with no "
            "inclusion make a note that loads on every turn.",
            "---\ntitle: Payments\ndomain: billing\n---",
            "move the note to the knowledge collection",
        ),
        # --- steering ------------------------------------------------------------------
        _rule(
            "steering-ext",
            "error",
            "A file in the steering folder does not end in .md.",
            "Kiro loads only .md files from the steering folder.",
            ".kiro/steering/python.txt",
            ".kiro/steering/python.md",
        ),
        _rule(
            "steering-size",
            "warning",
            "A steering file, or the always set, is too large.",
            "A file over lint.kiro_limits.file_chars_truncate characters is truncated; the "
            "always set over lint.budgets.always_chars costs context in every session.",
            "one 80,000 character always file",
            "a short always file plus manual or auto files for the detail",
        ),
        _rule(
            "steering-dup-rule",
            "warning",
            "The same bullet appears in more than one steering file.",
            "State each rule once so the files cannot drift apart.",
            "- Use ruff. (in python.md and style.md)",
            "- Use ruff. (in python.md only)",
        ),
        _rule(
            "steering-globs-key",
            "warning",
            "The front matter uses globs.",
            "globs is Cursor syntax; Kiro reads fileMatchPattern, so the file never matches.",
            'globs: "**/*.py"',
            'inclusion: fileMatch\nfileMatchPattern: "**/*.py"',
        ),
        _rule(
            "steering-auto-description",
            "warning",
            "An auto description is not written as a trigger.",
            "Kiro matches description against the request; write it as a trigger ('Use when "
            "...') of at least 20 characters.",
            "description: APIs",
            "description: Use when designing or reviewing REST APIs",
        ),
        _rule(
            "steering-numeric-prefix",
            "warning",
            "A steering file name starts with a number.",
            "Numeric prefixes collide and become the #reference and slash command name; Kiro's "
            "examples use domain first kebab case.",
            "01-api.md",
            "api-rest-conventions.md",
        ),
        _rule(
            "steering-file-name",
            "warning",
            "A steering file name is not lowercase kebab case.",
            "The file name is the #reference and slash command for manual and auto steering.",
            "API_Rules.md",
            "api-rules.md",
        ),
        _rule(
            "steering-always-size",
            "warning",
            "An always included file is above 16 KiB.",
            "An always file costs context in every session; move detail to manual or auto "
            "steering or a skill (lint.practice_limits.always_file_bytes).",
            "a 40 KiB always file",
            "a lean always file plus auto files",
        ),
        _rule(
            "steering-foundation-missing",
            "warning",
            "product.md, tech.md or structure.md is missing.",
            "Kiro includes these foundation files in every interaction by default.",
            "steering with only python.md",
            "steering with product.md, tech.md, structure.md and python.md",
        ),
        # --- skill ---------------------------------------------------------------------
        _rule(
            "skill-front-matter-required",
            "error",
            "SKILL.md does not start with front matter.",
            "Kiro reads a skill's name and description from its front matter.",
            "# Deploy\n\nSteps.",
            "---\nname: deploy\ndescription: Use when deploying\n---\n# Deploy",
        ),
        _rule(
            "skill-requires-metadata",
            "error",
            "SKILL.md lacks name or description.",
            "Both are required; only they load at startup.",
            "---\nname: deploy\n---",
            "---\nname: deploy\ndescription: Use when deploying the service\n---",
        ),
        _rule(
            "skill-name",
            "error",
            "The skill name breaks the naming rules.",
            "Lowercase letters, digits and single hyphens, at most 64 characters, and the same "
            "as the directory (Agent Skills specification).",
            "name: Deploy_Service  (in skills/deploy-service)",
            "name: deploy-service",
            ("skill-name-case",),
        ),
        _rule(
            "skill-description-length",
            "warning",
            "The skill description is over 1024 characters.",
            "Only name and description load at startup; keep the description short.",
            "a 2,000 character description",
            "one or two sentences that say when to use the skill",
        ),
        _rule(
            "skill-size",
            "warning",
            "The SKILL.md body is too long.",
            "Over lint.budgets.skill_lines lines or about lint.budgets.skill_tokens tokens; "
            "move detail under references/.",
            "a 900 line SKILL.md",
            "a short SKILL.md that points to references/*.md",
        ),
        _rule(
            "skill-misplaced",
            "warning",
            "SKILL.md sits directly in the skills folder.",
            "Kiro discovers a skill only in its own folder.",
            ".kiro/skills/SKILL.md",
            ".kiro/skills/deploy/SKILL.md",
        ),
        # --- spec and knowledge --------------------------------------------------------
        _rule(
            "spec-ears",
            "info",
            "An acceptance criterion is not in EARS form.",
            "Criteria under lint.spec.criteria_heading are expected to match "
            "lint.spec.ears_pattern (WHEN/IF/WHILE/WHERE ... SHALL). Info never fails lint.",
            "- Users can log in",
            "- WHEN a user submits valid credentials THE SYSTEM SHALL sign them in",
        ),
        _rule(
            "kn-schema",
            "error",
            "A knowledge note breaks the note schema.",
            "title, domain, type, status and verified_on are required; aliases, tags, related, "
            "sources, relations and review_by are optional; nothing else.",
            "---\ntitle: Payments\n---",
            "---\ntitle: Payments\ndomain: billing\ntype: concept\nstatus: current\n"
            "verified_on: 2026-11-01\n---",
        ),
        _rule(
            "kn-inclusion",
            "error",
            "A knowledge note has inclusion or fileMatchPattern.",
            "Notes are retrieved, never loaded as steering.",
            "inclusion: always",
            "no inclusion key",
        ),
        _rule(
            "kn-summary",
            "warning",
            "No level one heading and summary near the top of the note.",
            "The summary must sit within lint.knowledge.summary_within_lines lines so it lands "
            "in the first chunk.",
            "a note that opens with a table",
            "# Payments\n\nOne paragraph that says what the note covers.",
        ),
        _rule(
            "kn-frontmatter-size",
            "warning",
            "The note's front matter is over lint.knowledge.frontmatter_chars.",
            "Large front matter pushes the summary out of the first chunk.",
            "front matter with 40 aliases",
            "front matter with the few aliases people search for",
        ),
        _rule(
            "kn-section-size",
            "warning",
            "A section is over lint.knowledge.section_words words.",
            "Short sections retrieve as focused chunks.",
            "one 900 word section",
            "three sections under their own headings",
        ),
        _rule(
            "kn-identifiers-in-body",
            "warning",
            "An alias, or a CVE id in the title, never appears in the body.",
            "Retrieval matches on the body; identifiers people search for should appear in it.",
            "aliases: [PSP] with no PSP in the body",
            "a body that mentions PSP",
        ),
        _rule(
            "kn-stale",
            "warning",
            "review_by has passed or verified_on is too old.",
            "verified_on older than lint.knowledge.max_age_days, or a past review_by, marks a "
            "note that may be wrong.",
            "verified_on: 2024-01-01",
            "verified_on: 2026-11-01",
        ),
        _rule(
            "kn-duplicate",
            "warning",
            "Two notes share a title or an alias.",
            "Retrieval cannot tell them apart.",
            "two notes titled Payments",
            "one note, or distinct titles",
        ),
        _rule(
            "kn-related-unresolved",
            "warning",
            "A related note is not in the collection.",
            "The link leads nowhere.",
            "related: [refunds] with no refunds note",
            "related: [chargebacks] for a note that exists",
        ),
        # --- hooks ---------------------------------------------------------------------
        _rule(
            "hook-schema",
            "error",
            "The hook file breaks the V3 hook schema.",
            'A hook file has "version": "v1" and hooks[] entries with name, trigger and '
            "action; enabled is a boolean.",
            '{"hooks": [{"name": "tests"}]}',
            '{"version": "v1", "hooks": [{"name": "tests", "trigger": "Stop", '
            '"action": {"type": "command", "command": "make test"}}]}',
        ),
        _rule(
            "hook-trigger",
            "error",
            "The trigger is not a V3 trigger.",
            "Kiro V3 runs only its own trigger names; see docs/validation.md for the list.",
            '"trigger": "onSave"',
            '"trigger": "PostFileSave"',
        ),
        _rule(
            "hook-min-version",
            "warning",
            "The trigger needs a newer Kiro CLI than kiro.min_cli_version.",
            "Older installs skip the hook. The minimum per trigger is in "
            "lint.hook_trigger_min_cli.",
            '"trigger": "SubagentStop" with kiro.min_cli_version 3.1.0',
            "raise kiro.min_cli_version to 3.6.0, or use another trigger",
        ),
        _rule(
            "hook-legacy-file",
            "error",
            "A legacy hook form that Kiro V3 does not run.",
            "A *.kiro.hook file, when/then keys or agent hooks keyed by trigger; write the V3 "
            "file .kiro/hooks/<id>.json instead.",
            ".kiro/hooks/tests.kiro.hook",
            ".kiro/hooks/tests.json",
        ),
        _rule(
            "hook-action",
            "error",
            "The hook action is malformed.",
            "action.type is command (with action.command) or agent (with action.prompt).",
            '"action": {"type": "command"}',
            '"action": {"type": "command", "command": "make test"}',
        ),
        _rule(
            "hook-timeout-value",
            "error",
            "timeout is not a whole number of seconds, 0 or more.",
            "0 disables the timeout.",
            '"timeout": "60s"',
            '"timeout": 60',
        ),
        _rule(
            "hook-confirm",
            "error",
            "confirm is malformed or on the wrong hook.",
            "confirm needs a question and options with id and label, and only works on Stop "
            "command hooks.",
            '"confirm": {}',
            '"confirm": {"question": "Run the tests?", "options": [{"id": "yes", "label": "Yes"}]}',
        ),
        _rule(
            "hook-duplicate-name",
            "warning",
            "Two hooks in one file have the same name.",
            "Names identify hooks; duplicates are confusing.",
            "two hooks named tests",
            "tests and lint",
        ),
        _rule(
            "hook-use-aws",
            "warning",
            "A matcher names the removed use_aws tool.",
            "The built in use_aws tool is gone in V3; use the AWS MCP server.",
            '"matcher": "use_aws"',
            "a matcher on the AWS MCP server's tools",
        ),
        _rule(
            "hook-timeout",
            "warning",
            "A hook timeout above 300 seconds.",
            "A long hook blocks the session.",
            '"timeout": 900',
            '"timeout": 120',
        ),
        _rule(
            "hook-matcher-ignored",
            "warning",
            "A matcher on Stop or SessionStart.",
            "Matchers are ignored for these triggers.",
            '"trigger": "Stop", "matcher": "shell"',
            '"trigger": "Stop"',
        ),
        # --- agents --------------------------------------------------------------------
        _rule(
            "agent-schema",
            "error",
            "The agent file is not a JSON object.",
            "Kiro reads an agent as a JSON object.",
            '["reviewer"]',
            '{"name": "reviewer"}',
        ),
        _rule(
            "agent-name",
            "warning",
            "The agent has no name.",
            "A name is expected (configuration reference).",
            '{"description": "Reviews code"}',
            '{"name": "reviewer", "description": "Reviews code"}',
        ),
        _rule(
            "agent-legacy-key",
            "error",
            "A key that Kiro V3 does not read.",
            "allowedTools or toolsSettings without permissions, toolAliases, keyboardShortcut "
            "(lint.legacy_agent_keys). Run /upgrade-agent in Kiro and commit the result.",
            '"allowedTools": ["read"]',
            '"permissions": {"rules": [{"capability": "fs_read", "effect": "allow"}]}',
        ),
        _rule(
            "agent-unknown-key",
            "error",
            "A top level agent key outside lint.agent_fields.",
            "Kiro does not read it. An error in JSON agents, a warning in Markdown agents.",
            '"shortcut": "ctrl+r"',
            "remove the key",
        ),
        _rule(
            "agent-permissions",
            "error",
            "permissions.rules is malformed.",
            "Each rule is an object with a capability, an effect of allow, ask, deny or "
            "evaluate, and match/exclude as strings or lists of strings.",
            '"permissions": {"rules": [{"effect": "maybe"}]}',
            '"permissions": {"rules": [{"capability": "shell", "effect": "ask"}]}',
        ),
        _rule(
            "agent-permission-capability",
            "warning",
            "An unknown permission capability.",
            "Kiro knows a fixed set of capabilities; see docs/validation.md.",
            '"capability": "filesystem_read"',
            '"capability": "fs_read"',
        ),
        _rule(
            "agent-resource-budget",
            "warning",
            "file:// resources exceed lint.kiro_limits.",
            "More than 32 files or 100,000 characters in total, a file over 50,000 characters "
            "(truncated) or 1 MiB (skipped).",
            '"resources": ["file://docs/**"]',
            '"resources": ["file://docs/overview.md"]',
        ),
        _rule(
            "agent-use-aws",
            "warning",
            "The agent uses the built in use_aws tool.",
            "use_aws is gone in V3; use the AWS MCP server.",
            '"tools": ["use_aws"]',
            "the AWS MCP server under mcpServers",
        ),
        _rule(
            "agent-resource-scheme",
            "warning",
            "A resource is not a file:// or skill:// string or a knowledgeBase object.",
            "Kiro reads only these resource forms.",
            '"resources": ["docs/api.md"]',
            '"resources": ["file://docs/api.md"]',
        ),
        _rule(
            "agent-knowledge-base",
            "error",
            "A knowledgeBase resource is malformed.",
            "It needs a source (a file:// folder in the workspace) and a name unique within the "
            "agent; indexType is best or fast, autoUpdate a boolean; knowledge must be in tools.",
            '{"type": "knowledgeBase", "name": "docs"}',
            '{"type": "knowledgeBase", "name": "docs", "source": "file://docs"}',
        ),
        _rule(
            "agent-machine-path",
            "warning",
            "A resource under a home directory.",
            "A /Users/... or /home/... path does not resolve for the rest of the team.",
            '"file:///Users/jdoe/notes.md"',
            '"file://docs/notes.md"',
        ),
        _rule(
            "agent-tools-wildcard",
            "warning",
            'tools: ["*"] grants every tool.',
            "List the tags needed and gate the rest with permissions.",
            '"tools": ["*"]',
            '"tools": ["read", "shell"]',
        ),
        _rule(
            "agent-allowed-wildcard",
            "warning",
            'allowedTools: ["*"] disables every permission prompt.',
            "Allow read only tools and use permissions.rules for the rest.",
            '"allowedTools": ["*"]',
            '"permissions": {"rules": [{"capability": "fs_read", "effect": "allow"}]}',
        ),
        _rule(
            "agent-steering-glob",
            "warning",
            "file://.kiro/steering/** as a resource.",
            "It loads every steering file at startup and bypasses the inclusion modes.",
            '"resources": ["file://.kiro/steering/**"]',
            "leave steering to its inclusion modes",
        ),
        _rule(
            "agent-source-glob",
            "warning",
            "A file:// glob over source code.",
            "It injects the tree at every session start.",
            '"resources": ["file://src/**"]',
            '"resources": ["file://docs/architecture.md"]',
        ),
        _rule(
            "agent-prompt-file-missing",
            "warning",
            "prompt: file://... does not exist.",
            "The path is resolved relative to the agent file.",
            '"prompt": "file://prompts/missing.md"',
            '"prompt": "file://prompts/reviewer.md"',
        ),
        # --- settings ------------------------------------------------------------------
        _rule(
            "mcp-literal-secret",
            "error",
            "A secret in mcp.json holds a literal value.",
            "A token, secret, password, API key or Authorization value in env, headers or "
            "oauth.clientSecret reaches every machine and the history; use ${VAR}. This error "
            "stops a push.",
            '"env": {"API_TOKEN": "abc123"}',
            '"env": {"API_TOKEN": "${API_TOKEN}"}',
        ),
        _rule(
            "mcp-oauth",
            "error",
            "The oauth block of an MCP server is malformed.",
            "oauth.mode is browser, enterprise or auto; clientMetadataUrl is https://; Kiro "
            "ignores clientMetadataUrl when clientSecret is set (a warning).",
            '"oauth": {"mode": "device"}',
            '"oauth": {"mode": "browser"}',
        ),
        _rule(
            "mcp-timeout",
            "error",
            "timeout, timeoutMs or requestTimeout is not a positive whole number.",
            "They are milliseconds; requestTimeout bounds each call.",
            '"timeout": "30s"',
            '"timeout": 30000',
        ),
        _rule(
            "mcp-shape",
            "error",
            "mcp.json or one of its servers has the wrong shape.",
            "mcp.json is an object with an mcpServers mapping; autoApprove and disabledTools "
            "are lists of names, oauthScopes a list of strings, disabled a boolean.",
            '"autoApprove": "read"',
            '"autoApprove": ["read"]',
        ),
        _rule(
            "mcp-server-command",
            "warning",
            "An MCP server has neither command nor url.",
            "Kiro needs one of them to start or reach the server.",
            '"docs": {"args": ["serve"]}',
            '"docs": {"command": "docs-mcp", "args": ["serve"]}',
        ),
        _rule(
            "mcp-machine-path",
            "warning",
            "An MCP server uses a home directory path.",
            "The path will not work on other machines.",
            '"command": "/Users/jdoe/bin/docs-mcp"',
            '"command": "docs-mcp"',
        ),
        _rule(
            "mcp-registry-mode",
            "info",
            'An MCP server is not declared {"type": "registry"}.',
            "On machines governed by a Kiro MCP registry, every server that is not in the "
            'registry is hidden; in a V3 session such entries are declared {"type": '
            '"registry"}. Only reported when registry mode is enabled.',
            '"docs": {"command": "docs-mcp"}',
            '"docs": {"type": "registry"}',
        ),
        _rule(
            "lsp-shape",
            "warning",
            "lsp.json has no languages mapping.",
            "Code intelligence reads its servers from languages.",
            '{"python": {}}',
            '{"languages": {"python": {}}}',
        ),
        _rule(
            "sandbox-shape",
            "error",
            "sandbox.json is not an object, or a flag is not a boolean.",
            "enabled and mcpSandboxing are booleans.",
            '{"enabled": "yes"}',
            '{"enabled": true}',
        ),
        _rule(
            "sandbox-network-access",
            "error",
            "networkAccess is not a known value.",
            "It is DEFAULT_ALLOWED, COMMON_DEPENDENCIES or DEFAULT_BLOCKED (Kiro CLI 3.5).",
            '"networkAccess": "OPEN"',
            '"networkAccess": "COMMON_DEPENDENCIES"',
        ),
        _rule(
            "sandbox-cannot-loosen",
            "warning",
            "A project sandbox.json tries to loosen the policy.",
            "A project file can only tighten an active global policy, so enabled: false or "
            "DEFAULT_ALLOWED may have no effect.",
            '{"enabled": false}',
            '{"networkAccess": "DEFAULT_BLOCKED"}',
        ),
        _rule(
            "sandbox-unknown-key",
            "warning",
            "A sandbox.json key Kiro does not read.",
            "Known keys: enabled, networkAccess, fsMode, mcpSandboxing.",
            '{"network": "off"}',
            '{"networkAccess": "DEFAULT_BLOCKED"}',
        ),
        _rule(
            "cli-settings-shape",
            "error",
            "cli.json is not a JSON object.",
            "Kiro reads settings as an object.",
            '["chat.uiMode"]',
            '{"compaction.autoCompactionThreshold": 0.8}',
        ),
        _rule(
            "cli-settings-global-only",
            "error",
            "A global only setting in a workspace cli.json.",
            "Keys such as chat.agentEngine are read only from ~/.kiro/settings/cli.json; in a "
            "workspace they do nothing.",
            '.kiro/settings/cli.json: {"chat.agentEngine": "v3"}',
            "set it in ~/.kiro/settings/cli.json",
        ),
        # --- workflows -----------------------------------------------------------------
        _rule(
            "workflow-schema",
            "error",
            "The workflow recipe breaks the recipe schema.",
            "A name and a non empty steps list; inputs maps names to descriptions; each node "
            "has an id and a known type with its required fields.",
            '{"name": "release"}',
            '{"name": "release", "steps": [{"id": "build", "type": "step", "agent": "dev", '
            '"prompt": "Build"}]}',
        ),
        _rule(
            "workflow-duplicate-id",
            "error",
            "Two nodes in a recipe share an id.",
            "Node ids are unique in the recipe.",
            'two nodes with "id": "build"',
            '"id": "build" and "id": "test"',
        ),
        _rule(
            "workflow-repeat",
            "error",
            "A repeat node is malformed.",
            "maxIterations from 1 to 1000, onMaxIterations abort, continue or pause, and at "
            "most one of stopCondition or stopWhen.",
            '{"type": "repeat", "steps": [...]}',
            '{"type": "repeat", "maxIterations": 5, "steps": [...]}',
        ),
        _rule(
            "workflow-file-name",
            "warning",
            "The file name is not the kebab case of the recipe name.",
            "Kiro saves a recipe as the kebab case of its name.",
            "ReleaseFlow.workflow.json for name: Release flow",
            "release-flow.workflow.json",
        ),
        _rule(
            "workflow-unknown-key",
            "warning",
            "A top level recipe key Kiro ignores.",
            "It has no effect.",
            '"author": "jdoe"',
            "remove the key",
        ),
        _rule(
            "workflow-depth",
            "error",
            "More than 8 nesting levels.",
            "The workflow authoring documentation limits nesting depth.",
            "sequences nested ten deep",
            "a flatter recipe",
        ),
        _rule(
            "workflow-size",
            "error",
            "More than 50 step nodes.",
            "Watch nodes and repeat iterations do not count.",
            "a recipe with 60 steps",
            "two recipes",
        ),
        # --- review --------------------------------------------------------------------
        _rule(
            "review-size",
            "error",
            "REVIEW.md or REVIEW_RULES.yaml is over lint.kiro_limits.review_file_bytes.",
            "Kiro reviewer reads each file up to 128 KB.",
            "a 200 KB REVIEW.md",
            "a REVIEW.md under 128 KB",
        ),
        _rule(
            "review-rules-shape",
            "error",
            "REVIEW_RULES.yaml has the wrong shape.",
            "A YAML mapping; default-rule and file-exclusions are mappings; custom-rules is a "
            "list of mappings with id and rule.",
            "custom-rules: no-print",
            "custom-rules:\n  - id: no-print\n    rule: Do not use print",
        ),
        _rule(
            "review-unknown-key",
            "warning",
            "A REVIEW_RULES.yaml key not in lint.review_rule_keys.",
            "Kiro fails a review on an unknown rule field.",
            "custom-rules:\n  - id: x\n    rule: y\n    severity: high",
            "custom-rules:\n  - id: x\n    rule: y\n    blocking: true",
        ),
        # --- kiroignore ----------------------------------------------------------------
        _rule(
            "kiroignore-syntax",
            "error",
            "A .kiroignore line does not do what it seems to.",
            "A trailing backslash escapes nothing; ** glued to other characters acts like *.",
            "build/**.log",
            "build/**/*.log",
        ),
        _rule(
            "kiroignore-secrets",
            "warning",
            "The root .kiroignore does not hide .env* or *.pem files.",
            "Without them the agent can read local secrets.",
            "node_modules/",
            "node_modules/\n.env*\n*.pem",
        ),
        # --- prompts and workspace -----------------------------------------------------
        _rule(
            "prompt-name-length",
            "warning",
            "A prompt name is over 50 characters.",
            "Kiro limits prompt names to 50 characters.",
            "a 70 character prompt file name",
            "review-pull-request.md",
        ),
        _rule(
            "autoload-hook-missing",
            "warning",
            "No SessionStart hook runs steersync pull.",
            "A Kiro session then starts with whatever is on disk. steersync setup adds it to "
            "~/.kiro.",
            "no hook in .kiro/hooks or ~/.kiro/hooks",
            "steersync setup",
        ),
        _rule(
            "autoload-mcp-missing",
            "warning",
            "No MCP server that runs steersync is registered.",
            '"pull kiro config" is then not available in chat. steersync setup adds it.',
            "no steersync entry in settings/mcp.json",
            "steersync setup",
        ),
    ]
)

# Ids built at run time: the prefix, then the part the configuration or PyMarkdown adds.
PREFIX_RULES: dict[str, RuleDoc] = dict(
    [
        _rule(
            "forbidden-",
            "error",
            "Text matches a secret pattern from lint.forbidden_patterns.",
            "A secret in the central repository reaches every machine and its history, so this "
            "error stops a push. The part after forbidden- is the pattern id.",
            "api_token = <the literal token>",
            "read the secret from the environment or a secret store",
        ),
        _rule(
            "markdown-",
            "warning",
            "A PyMarkdown style rule (markdown-MD001 and so on).",
            "Style only; the severity is lint.pymarkdown.severity and rules can be turned off "
            "in lint.pymarkdown.disabled_rules. The part after markdown- is the PyMarkdown id.",
            "#Title",
            "# Title",
        ),
    ]
)

# PyMarkdown rule -> the lint --fix fixer that repairs it.
MARKDOWN_FIXES: dict[str, str] = {
    "MD001": "md-heading-increment",
    "MD004": "md-ul-style",
    "MD005": "md-list-indent",
    "MD007": "md-list-indent",
    "MD009": "md-trailing-space",
    "MD010": "md-hard-tabs",
    "MD019": "md-heading-space",
    "MD021": "md-heading-space",
    "MD022": "md-blanks-around",
    "MD023": "md-heading-space",
    "MD027": "md-quote-space",
    "MD029": "md-ol-prefix",
    "MD030": "md-list-space",
    "MD031": "md-blanks-around",
    "MD032": "md-blanks-around-lists",
    "MD035": "md-hr-style",
    "MD046": "md-code-style",
    "MD047": "md-final-newline",
    "MD048": "md-fence-style",
}

EXIT_CODES: dict[int, ExitCodeDoc] = {
    doc.code: doc
    for doc in (
        ExitCodeDoc(0, "ok", "Success, also --best-effort failures, which only warn.", ""),
        ExitCodeDoc(
            1,
            "failure",
            "An unexpected error, or a plan the user cancelled.",
            "rerun with --log-level DEBUG to see the cause",
        ),
        ExitCodeDoc(
            2,
            "config-error",
            "A configuration error, a command line usage error, or input needed in a run that "
            "cannot prompt.",
            "steersync config validate; add --yes when no one can answer",
        ),
        ExitCodeDoc(3, "git-error", "git failed.", "steersync doctor"),
        ExitCodeDoc(
            4,
            "lint-findings",
            "Lint findings at or above lint.fail_level remain, or lint --diff found fixes.",
            "steersync lint --fix, then steersync explain <rule-id> for the rest",
        ),
        ExitCodeDoc(
            5,
            "conflict",
            "Conflicting changes, a backup that could not be taken, a plan step that failed, "
            "or a fleet command where a repository failed.",
            "steersync status -v (or steersync fleet doctor)",
        ),
        ExitCodeDoc(
            6,
            "unsafe-path",
            "A path escaped the directory it must stay in.",
            "steersync config collections",
        ),
        ExitCodeDoc(
            7,
            "limit-exceeded",
            "Central or local content exceeds sync.max_files or sync.max_total_bytes.",
            "steersync config show",
        ),
        ExitCodeDoc(
            8,
            "lock-timeout",
            "Timed out waiting for another steersync process using the same cache.",
            "wait for the other process, then rerun; steersync fleet doctor lists stale locks",
        ),
        ExitCodeDoc(
            9,
            "gitlab-error",
            "A GitLab API error, or the token is missing.",
            "set GITLAB_TOKEN, then steersync doctor",
        ),
        ExitCodeDoc(
            10,
            "too-old",
            "doctor --kiro --strict: the machine or its agents are below the supported V3 "
            "baseline; or the central repository needs a newer steersync.",
            "steersync doctor --kiro; uv tool upgrade steersync when steersync is too old",
        ),
        ExitCodeDoc(
            11,
            "fix-failed",
            "lint --fix: a fix failed verification; that file was left untouched.",
            "steersync lint --diff, then fix the file by hand",
        ),
        ExitCodeDoc(130, "interrupted", "Interrupted (Ctrl-C).", "rerun the command"),
    )
}

_FIXERS: dict[str, Fixer] = {fixer.rule_id: fixer for fixer in ALL_FIXERS}


def fix_doc(fix_id: str, config: FixConfig | None = None) -> FixDoc | None:
    """A lint --fix fixer with its class under ``config`` (the defaults when None)."""
    fixer = _FIXERS.get(fix_id)
    if fixer is None:
        return None
    return FixDoc(fix_id, safety_of(fix_id, config or FixConfig()), fixer.summary)


def rule_doc(rule_id: str) -> RuleDoc | None:
    """The entry for a rule id: exact first, then a prefix entry for built ids."""
    if rule_id in RULES:
        return RULES[rule_id]
    for prefix, doc in PREFIX_RULES.items():
        if rule_id.startswith(prefix) and len(rule_id) > len(prefix):
            fixes = doc.fixes
            if prefix == "markdown-":
                md = rule_id.removeprefix(prefix).upper()
                fixes = (MARKDOWN_FIXES[md],) if md in MARKDOWN_FIXES else ()
            return doc._replace(id=rule_id, fixes=fixes)
    return None


def exit_code_doc(value: str) -> ExitCodeDoc | None:
    return EXIT_CODES.get(int(value)) if value.isdigit() else None


def all_ids() -> list[str]:
    """Every id explain knows: rules, prefixes (with a trailing *), fixes, exit codes."""
    return [
        *sorted(RULES),
        *(f"{prefix}*" for prefix in sorted(PREFIX_RULES)),
        *sorted(set(_FIXERS) - set(RULES)),
        *(str(code) for code in sorted(EXIT_CODES)),
    ]


def suggestions(word: str) -> list[str]:
    candidates = [*RULES, *_FIXERS, *PREFIX_RULES]
    return difflib.get_close_matches(word, candidates, n=3, cutoff=0.6)
