# Kiro integration

How steersync starts with Kiro, the supported versions, hooks and the MCP tools.

## Starting Kiro in any repository

The goal is that anyone who clones a project and starts Kiro gets the whole configuration
without asking for it. `steersync setup` makes that true once per machine, in `~/.kiro`, so
it covers every repository; teams that prefer to commit the pieces into each project use
`steersync init --kiro` instead:

| Piece | What it does | Written by |
|---|---|---|
| `hooks/steersync.json` | A V3 `SessionStart` hook running `steersync pull --quiet --best-effort` (through `uvx`, pinned to the installed version), so the session starts from the latest merged configuration. Bounded git time; never fails the session. | `steersync setup` in `~/.kiro`, or `steersync init --kiro` (or `steersync kiro-hook --write`) in the repository |
| `settings/mcp.json` | The steersync MCP server, so "pull the kiro config", "push my steering", "raise an MR for the kiro config" or "validate the agents" work in chat. | `steersync setup` in `~/.kiro`, or `steersync init --kiro` in the repository (merged into an existing file, other servers kept) |
| `.git/hooks/pre-push` | Proposes `.kiro/` on every push of the project. | `steersync setup`, or `steersync init --hook` |

Kiro then loads what it finds: always on steering in every session, `fileMatch`, `manual`
and `auto` steering on CLI V3, skills on demand, prompts as slash commands, hooks and
settings. `steersync lint` warns (`autoload-hook-missing`, `autoload-mcp-missing`) when a
repository lacks either piece.

## Kiro integration

**MCP resources and prompts.** Besides its tools, the MCP server publishes read only
resources, which cost no tool call: `steersync://collections`, `steersync://status`,
`steersync://rules` and `steersync://effective/{collection}` (add `?cwd=/path/to/project`
for another project). Three prompts show up as slash commands: `/review-steering <path>`,
`/create-skill <name> <purpose>` and `/explain-lint-finding <rule-id>`. A failed tool call
names the error and its exit code, gives the reason and the terminal command that shows or
fixes it.

**Governed machines.** Where a Kiro MCP registry governs the machines, only `mcp.json`
servers declared `{"type": "registry"}` run. Set `lint.mcp_registry_mode: true` in the
central configuration and lint reports every other server (`mcp-registry-mode`, info).

**Session hook (V3).** `steersync setup` creates `~/.kiro/hooks/steersync.json`
(`steersync init --kiro` or `steersync kiro-hook --write` create `.kiro/hooks/steersync.json`
in a repository) with a `SessionStart` trigger that runs
`steersync pull --quiet --best-effort` through
`uvx --quiet --python ">=3.14" --from "steersync==<version>"`, so it never depends on which
`steersync` comes first on Kiro's `PATH`. Run `steersync setup --yes` again after upgrading
to move the pin. The hook prints at most `hook.max_output_chars` (3,000) characters and
says so when it cuts its output, because Kiro CLI 3.6 and later pass only the start of
longer hook output to the agent. Field reports say Kiro hooks
fire only in headless runs or with a custom agent active, so treat them as a convenience and
keep the git hook as the dependable trigger.

### Supported Kiro versions

steersync supports Kiro V3 only: Kiro CLI `kiro.min_cli_version` (3.1.0) or later running the
V3 agent harness, and Kiro IDE `kiro.min_ide_version` (1.4.86) or later, which reads the same
schema. Both minimums are configuration, not code. `steersync doctor --kiro` (add `--json`
for machines, `--strict` to exit 10), the `kiro_check` MCP tool and the session hook (at most
once a day) check `kiro-cli --version`, `chat.agentEngine` and your agent files:

- kiro-cli below the minimum, or any engine other than V3: upgrade kiro-cli and run
  `kiro-cli settings chat.agentEngine v3`.
- Agent files with keys V3 does not read (`allowedTools` or `toolsSettings` without
  `permissions`, `toolAliases`, `keyboardShortcut`): open the agent in Kiro, run
  `/upgrade-agent` and commit the result. The keys `/upgrade-agent` keeps next to
  `permissions` (and its `kiroUpgrade` block) are accepted.

The probes never start a chat, so they use no Kiro credits, and the check never fails a
sync. Set `STEERSYNC_NO_KIRO_CHECK=1` to silence the session hook notice.

Each release is checked against the newest Kiro CLI at the time, `kiro.verified_cli_version`
(3.8.1). A newer kiro-cli is never a problem: `steersync doctor --kiro` adds one line of
information, and the JSON report and the `kiro_check` tool carry `newer_than_verified`.

```text
steersync 0.12.0 was checked against Kiro CLI 3.8.1; you run 3.9.0. Newer Kiro features may not be linted yet.
```

### Kiro CLI releases and what steersync does

| Kiro CLI | Change | steersync |
|---|---|---|
| 3.2.0 | MCP sign in works without an `oauth` block. | No change: `oauth` is already optional. |
| 3.3.0 | `compaction.autoCompactionThreshold`, also in a workspace `cli.json`. | The `cli-settings` collection accepts it. |
| 3.4.0 | `PermissionRequest` hook; `PreToolUse` may return `updatedInput`. | The trigger is known; `hook-min-version` warns when `kiro.min_cli_version` is older. |
| 3.5.0 | `auth.portalUrl`, `kiro-cli mcp idp setup`. | `auth.portalUrl` is global only, so a workspace `cli.json` may not set it. |
| 3.6.0 | `SubagentStop` hook; hook output over 3,000 characters is saved to a file. | `SubagentStop` is a trigger with a minimum version; the session hook output is bounded. |
| 3.7.0 | `UserPromptSubmit` can block; MCP servers can serve skills. | Nothing to lint. Central skills are not served over MCP. |
| 3.8.0 | Memories sync across devices. | Memories are never synced by steersync. |
| 3.8.1 | Kiro reviewer (Preview): `REVIEW.md`, `REVIEW_RULES.yaml`. | The opt in `review` collection. |

### Kiro reviewer files

Kiro reviewer (Preview, Kiro CLI 3.8.1) reads guidance from `REVIEW.md` and rules from
`REVIEW_RULES.yaml` at the repository root. To share them through the central repository,
switch the collection on:

```yaml
collections:
  review:
    enabled: true
```

The `review` lint profile checks the size limit (128 KB), the shape of
`REVIEW_RULES.yaml` and its keys (see [validation](validation.md)). After a pull that
changes either file, steersync reminds you to commit them: Kiro reads them from the point
where a branch split from its base, so they apply after they merge.

**MCP server.** `steersync setup` registers the server in `~/.kiro/settings/mcp.json`
(`steersync init --kiro` in a repository's `.kiro/settings/mcp.json`)
(`steersync mcp-config` prints the fragment). It runs through
`uvx --python ">=3.14" --from "steersync[mcp]==<version>" steersync mcp`, so nothing needs
installing (the Python constraint matters: uvx otherwise uses its default interpreter, and the
server exits before Kiro connects when that is older than 3.14), and it
auto approves only the read only tools. The server is built on the MCP Python SDK v2
(`MCPServer`, specification 2026-07-28): every tool returns a typed report with an output
schema, failures are error results the agent can read, pull and push report progress as a
percentage of 100 (the same phases and git percentages as the command line bar), and
tools carry titles and read only, destructive and idempotent hints. A forced pull overwrites
local edits, so the server asks the user first (elicitation) when the client supports it and
otherwise needs `confirm: true`. The server tells the agent which tool answers
which request, so plain sentences work:

| Say | Tool |
|---|---|
| "pull / sync / refresh the kiro config", "update the steering and skills" | `pull_kiro_config` |
| "push / propose / share my kiro config", "sync my steering up" | `push_kiro_config` |
| "raise / open an MR for the kiro config", "merge request link" | `raise_merge_request` |
| "what changed", "status", "any open proposals for this repo" | `diff_kiro_config` |
| "validate / lint / check the kiro config, agents, hooks, skills" | `validate_kiro_config` |
| "what is synced and where" | `list_kiro_collections` |
| "is steersync set up", "why does the sync fail" | `doctor_kiro_config` |
| "is my Kiro supported", "do my agents need upgrading" | `kiro_check` |
| "what would setup change", "set this machine up" | `plan_setup`, then `apply_plan` |
| "push / pull all my repositories" | `plan_fleet`, then `apply_plan` |
| "fix the lint findings", "tidy the steering" | `propose_fixes`, then `apply_fixes` |

The `plan_*` and `propose_fixes` tools write nothing and return a `plan_id`. `apply_plan` and
`apply_fixes` rebuild the plan, refuse a `plan_id` that no longer matches (`stale_plan`), and
ask the user once: one form with the steps (defaults ticked), `approve`, and
`allow_destructive` only when a step has no backup; for fixes, `apply_safe` (on) and the
unsafe fixes (none ticked). A client that cannot show a form gets an error asking it to show
the plan to the user and call again with the same `plan_id` and `confirm=true`. Forms never
ask for secrets.
| "which repos have unpushed kiro changes", "fleet status" | `fleet_status` (read only) |

Every tool accepts a `collections` list. Kiro does not pass the shell's `PATH`,
`SSH_AUTH_SOCK`, proxy variables or `GITLAB_TOKEN` to MCP servers, so the rendered entry
forwards them explicitly through `env`; use `steersync init --mcp-command /abs/path/uvx`
if `uvx` is not on Kiro's path.

**When something fails.** The server keeps the session usable whatever a tool meets:

- Every failure is an error result. steersync and file errors carry their message. Anything
  else is named (`unexpected ValueError: ...`) and its traceback goes to the server log on
  standard error, never to standard output, which carries only protocol messages.
- Every tool finishes or fails inside `mcp.tool_budget_seconds` (150). git and GitLab
  retries go first, then timeouts are lowered, until the slowest possible push fits. A tool
  still running 10 seconds after its budget ends with
  `steersync did not finish within 150 s; run diff_kiro_config to see what was applied`.
  The budget plus those 10 seconds must stay inside `mcp.request_timeout_ms` (180,000), so
  Kiro always receives the error instead of giving up on the call. `doctor_kiro_config`
  probes the central repository for at most `git.probe_timeout_seconds` (15), well inside
  the budget.
- A call that runs out of time, or that Kiro cancels, ends its git process group, ssh
  included, and starts no further git.
- Writing tools (`pull_kiro_config`, `push_kiro_config`, `raise_merge_request`,
  `apply_plan`, `apply_fixes`) for the same repository run one after another. A fleet plan
  waits for other fleet plans. Read only tools never wait.
- When Kiro closes the server, by closing its input or with SIGTERM, every git process the
  server started ends with it.

The entry's `timeout` and `requestTimeout` come from `mcp.startup_timeout_ms` and
`mcp.request_timeout_ms`:

```yaml
mcp:
  startup_timeout_ms: 60000     # "timeout" in the mcp.json entry
  request_timeout_ms: 180000    # "requestTimeout" in the mcp.json entry
  tool_budget_seconds: 150      # each tool finishes or fails inside this
  warm_timeout_seconds: 300     # setup step mcp.warm
```

The hooks use the same fitting: a push or pull started by the pre-push hook or the session
hook takes at most `hook.timeout_seconds` (60).

**Which steersync Kiro starts.** The session hook and the MCP entry pin the version that
wrote them. `steersync doctor` and the `doctor_kiro_config` tool show the installed version
and both pins, and say so when they differ:

```text
Kiro starts steersync 0.9.0 but 0.12.0 is installed: run steersync setup --yes
```

`steersync setup --yes` then moves both pins (step `mcp.pin` and `hook.session`) and keeps
every other server unchanged. After registering or moving the pin, setup runs the pinned
`uvx` command once with `--version` (step `mcp.warm`), so the first Kiro start does not spend
its 60 second start window downloading steersync. A failed download is a note, not a failed
step. `--no-mcp` skips it.

`steersync doctor --check-update` asks the package index (`update.index_url`, at most
`update.timeout_seconds`, 3) for the newest release and prints one line, such as
`0.11.0 installed, 0.12.0 available: uv tool upgrade steersync`. Without the flag doctor
makes no such request. A failed request is one note line and does not change the exit
code.

**Custom agents.** On Kiro CLI V3 custom agents inherit steering, skills and `AGENTS.md` by
default, so list only the always on steering files in `resources` and reference skills with
`skill://.kiro/skills/*/SKILL.md`. A `file://.kiro/steering/**/*.md` glob loads every document
at startup and defeats the `fileMatch`, `manual` and `auto` inclusion modes.
