# Changelog

All notable changes to this project are documented here. The format follows
Keep a Changelog and the project uses semantic versioning.

## [Unreleased]

## [1.0.0] - 2026-12-06

### Changed

- **Breaking:** one proposal branch, and so one merge request, per project and user. The default `branch.template` is now `kiro-config/{project}/{user}`: every push updates that branch (guarded by `--force-with-lease`) instead of opening a new branch and merge request for each new content. A push of content the branch already holds pushes nothing (`already-proposed`), and every push (also an identical one) replaces your `{user}-{hash}` branches from older versions. Add `-{hash}` to the template for the previous behaviour. `fleet` and `status` know which content is proposed from `proposals.json` in the state folder. Without a GitLab token the push line now says that steersync cannot close the replaced merge requests.
- `steersync fleet` shows the merge request link after a push: in the toast (20 seconds), on the status line until the next action, and first in the detail pane, where a click opens it. `m` opens it (now in the footer) and `u` copies it.

### Fixed

- The CI gate's R13 timing test allows for slower Windows runners. The Windows test job was being cancelled after 25 minutes: the suite now runs in parallel (pytest-xdist) on every runner, with temp files on the Windows runner's D: drive.

## [0.17.0] - 2026-12-06

### Added

- CI gate phase 3 (docs/plans/kiro-ci-gate-build.md, tasks 11 and 12): `steersync ci housekeeping`, run from a pipeline schedule, closes proposals that a newer one of the same user and project supersedes, warns idle proposals with a note and the `kiro-gate::stale` label, closes them when still idle after `close_after_days` (never without notice), and removes the label when a proposal is active again; `--dry-run` changes nothing. New guide `docs/ci-gate.md`: the checks, `steersync-ci.yaml`, GitLab project settings, tokens, labels and the full pipeline file, which a test keeps in step with the commands.

## [0.16.0] - 2026-12-06

### Added

- CI gate phase 2 (docs/plans/kiro-ci-gate-build.md, tasks 9 and 10): `steersync ci report` keeps one summary note per merge request up to date and sets pass, fail and overlap labels; `ci mr` warns when another open proposal for the same project changes the same files; `steersync ci main` gates the whole default branch after a merge; `steersync ci catalogue` publishes `INDEX.json`, `INDEX.md` and `scores.json`; `steersync ci open-issue` opens one issue when the default branch fails. `CI_JOB_TOKEN` is sent as `JOB-TOKEN`.

## [0.15.0] - 2026-12-06

### Added

- `steersync ci mr`, the CI gate for merge requests on the central repository (phase 1 of docs/plans/kiro-ci-gate-build.md): scope, layout allow list, junk files, secrets, lint and format with the fix command, Kiro hard limits, behind the target or conflicting, exact and near duplicates, and a quality score per file. Settings live in `steersync-ci.yaml` on the target branch (`steersync schema export --kind ci`). Reports: JUnit, GitLab Code Quality, SARIF, `summary.json`, `scores.json`, `duplicates.md`, `fixes.diff`. New exit codes 20, 21 and 22.

## [0.14.0] - 2026-12-06

### Added

- Each release carries an SBOM, `steersync-X.Y.Z.cdx.json` (CycloneDX 1.5 from `uv.lock`), checksummed and attested with the wheel and sdist. CONTRIBUTING.md documents the checks before PyPI and a yank policy.
- The built wheel is also smoke tested on Windows before publishing.
- `steersync doctor` checks path and git edge cases: names in the central repository that differ only by case or Unicode form, Windows paths over 260 characters without `core.longpaths`, linked worktrees, submodules, `core.hooksPath` hook managers and `GIT_DIR`/`GIT_WORK_TREE` in the environment. `doctor --json` prints them.
- Tests: a Hypothesis state machine over pull, forced pull, crashed pull, push, local and central edits and restore; fault injection for GitLab 429/502/503, dropped git connections, a full disk and a read only file system; the MCP server against 2025-11-25 and 2026-07-28 clients, with a golden `tools/list` snapshot.

### Fixed

- `steersync restore` backs up the files it replaces first, so an edit made after the backup is never lost and a restore can be undone.

## [0.13.0] - 2026-12-06

### Added

- `steersync new steering|skill|agent|hook|prompt NAME` writes a file that passes lint, with the inclusion mode asked for steering and an `evals/triggers.json` placeholder for skills.
- `steersync budget` estimates the tokens of steering, skills, agents and AGENTS.md (characters / 4) and what Kiro loads on every request; `--max-always N` exits 4 above N.
- `steersync explain ID` explains a lint rule id, a fix id or an exit code; `--list` prints every id. A test keeps the catalogue in step with the rules.
- `steersync import` converts Claude, Cursor, Copilot or AGENTS.md rules into Kiro steering; `steersync export --to power|agents-md` writes a Kiro power or one AGENTS.md.
- `steersync search`, `show` and `why`: find text in the central repository, print a central file and who receives it, and say where a local file comes from.
- `steersync completion bash|zsh|fish [--install]`, with completion of collection names and backup ids.
- `steersync doctor --bundle` writes a redacted support zip with a correlation id.
- `steersync status` shows each proposal's merge request (open, merged, closed) when a GitLab token is set, and says `steersync pull` once it is merged.
- `steersync schema export --kind config`; config files steersync writes name the schema for editors.
- `steersync.central.yaml` in the central repository sets `format` and `min_client`: an older steersync still pulls, shows an upgrade notice and refuses to push (exit 10).
- Lint rule `mcp-registry-mode` (info, with `lint.mcp_registry_mode: true`) for machines governed by a Kiro MCP registry; `mcp-server-command` no longer warns on registry entries.
- MCP: resources `steersync://collections`, `steersync://status`, `steersync://rules` and `steersync://effective/{collection}`; prompts `review-steering`, `create-skill` and `explain-lint-finding`; an "Order" block in the server instructions; every tool error names its exit code and the command to run.

### Fixed

- A pull interrupted midway no longer leaves files that the next pull mistakes for local edits: a journal next to the sync record is recovered first. Directories are fsynced after each rename.
- A GitLab 429 without `Retry-After` waits 60 seconds (capped by the maximum backoff), and GitLab retries share a budget of 20 per run.

## [0.12.4] - 2026-12-06

### Changed

- docs: architecture lists every module; configuration lists the less common settings (#62)

## [0.12.3] - 2026-12-06

### Changed

- ci: docs only pull requests run lint alone and merge automatically (#61)

## [0.12.2] - 2026-12-06

### Changed

- docs: README lists the platforms and installs a release with curl or wget (#60)

## [0.12.1] - 2026-12-06

### Changed

- ci: release every merged pull request, with install commands in the notes (#59)

## [0.12.0] - 2026-12-06

### Changed (breaking)

- `steersync fleet` on a terminal opens a full screen application: one screen with the
  table, a detail pane that follows the cursor, a progress line and the key bar. Select rows
  with `space` or `a`, press `p` to push or `l` to pull; there is no confirmation. `o`
  overwrites local edits after a backup and is the only question. The menu and checkbox loop
  is gone.
- The plain fleet table has the columns `# Repository Project State Push Pull Proposal`,
  shows each state as a glyph and a word, and lists errors under the table.
- Requires rich 14.2 or later and the new dependency Textual 8.2.
- `steersync status` is a summary. It shows the central repository, the state of the
  repository, one line per collection with changes (to push, to pull, changed on both
  sides), the number of open proposals, the lint counts and the next step. Files, proposal
  branch names and lint findings are listed with `-v`. `~/.kiro` is shown only with
  `--global` (or `fleet.include_global: true`). Outside a repository it prints one line that
  points to `steersync fleet`. It exits 5 when the repository is in state `error`, as
  `steersync fleet status` does. `status --json` is unchanged.
- `hook.timeout_seconds` bounds a whole push or pull started by a hook, not each git call.
  git and GitLab retries and timeouts are lowered until the slowest possible run fits.

### Added

- `steersync fleet --plain`, and `ui.mode` and `ui.theme` take effect: the table is printed
  instead of the application without a terminal, with `TERM=dumb`, or with `CI` or
  `STEERSYNC_PLAIN` set.
- Live progress per repository in the fleet application, and a total bar. Ctrl C or `q` ends
  the running git process group and skips the rest.
- `fleet status --json` gains `merge_request_iid`; with a GitLab token, proposed rows show
  their merge request number.
- `steersync fleet status --json` gives each repository a `proposals` list: every open
  proposal branch of its project on the central repository.
- `git.https_token_auth` (off by default): git over HTTPS authenticates with the token in
  `$GITLAB_TOKEN`, sent as an HTTP header to the central host only. It reaches git through
  the environment, never the command line, and logs mask it.
- `steersync doctor` and the `doctor_kiro_config` MCP tool report the transport: scheme and
  host, credential source, proxy, and whether `git ls-remote` reaches the central repository
  within `git.probe_timeout_seconds`.
- Kiro CLI 3.8.1 support. `SubagentStop` (Kiro CLI 3.6) is a hook trigger in the linter and
  the hook schema. `hook-min-version` warns when a trigger needs a newer Kiro CLI than
  `kiro.min_cli_version`; the minimum per trigger is `lint.hook_trigger_min_cli`.
- An opt in `review` collection for the Kiro reviewer files `REVIEW.md` and
  `REVIEW_RULES.yaml` at the repository root, with the `review` lint profile
  (`review-size`, `review-rules-shape`, `review-unknown-key`). After a pull that changes
  them, steersync reminds you to commit them.
- `kiro.verified_cli_version` (3.8.1): `steersync doctor --kiro` adds one line of
  information when kiro-cli is newer, and the `kiro_check` tool reports
  `newer_than_verified`. Never a problem and never an exit code.
- `mcp.json`: `requestTimeout` is checked by `mcp-timeout`, and `oauthScopes` must be a list
  of strings (`mcp-shape`).
- `chat.notificationSound` and `chat.startFullscreen` are global only keys in a workspace
  `cli.json`, as the Kiro settings reference marks them.
- `steersync push` and `steersync pull` show a progress bar on a terminal, with the real
  percentages that `git --progress` reports for the refresh and the transfer, and the time
  left. `--quiet`, `--json` and output that is not a terminal turn it off. `fleet push` and
  `fleet pull` show one bar per repository, labelled `2 of 5 ~/code/app`.
- A run is a fixed sequence of weighted phases (`ui.progress.weights`). A phase that git
  does not measure moves by time against `ui.progress.expected_seconds`, up to 90 percent,
  then waits. With `ui.progress.learn` the expected durations become a moving average per
  central host in `$XDG_STATE_HOME/steersync/timings.json`. The bar never goes backwards.
- New `ui` configuration section: `ui.mode`, `ui.theme` and `ui.progress`.
- A push with new content replaces your own earlier proposals for the same project: their
  merge requests are closed with a note when a GitLab token is set, and their branches are
  deleted. Other people's proposals are never touched. `branch.supersede_own: false` keeps
  them. `--dry-run` says what would be replaced; JSON output lists them in `superseded`.
- `mcp` configuration: `startup_timeout_ms` and `request_timeout_ms` become `timeout` and
  `requestTimeout` in the rendered `mcp.json` entry. Every MCP tool finishes or fails inside
  `mcp.tool_budget_seconds` (150).
- `steersync doctor` and `doctor_kiro_config` show the installed version and the versions the
  Kiro session hook and MCP entry pin, with one line when these differ.
- `steersync doctor --check-update` asks the package index (`update.index_url`) for the
  newest release. It makes no request without the flag.
- `steersync setup` moves stale pins (step `mcp.pin`) and downloads the pinned MCP server
  once (step `mcp.warm`), so Kiro's first start does not wait.

### Changed

- A git failure caused by a missing or refused credential, a refused SSH key or a blocked
  port 22 says what to do next, and is never retried.
- The Kiro session hook (`steersync pull --quiet --best-effort`) prints at most
  `hook.max_output_chars` (3,000) characters, because Kiro CLI 3.6 passes only the start of
  longer hook output to the agent.
- The MCP server reports push and pull progress as a percentage of 100, sent only when it
  grows, instead of three or four numbered steps.
- `sync.push` and `sync.pull` take `on_tick` (typed `progress.Tick` events) instead of
  `progress`. git push, fetch and clone stream their progress when someone listens.

### Fixed

- The warning about other open proposals is one line on standard error, with a count
  and no branch names (`steersync status -v` lists them). It is no longer printed twice.
- `md-heading-space` is a safe fix only while the rendered Markdown is unchanged: PyMarkdown's
  heading fix can also move an indented list item, and then the fix is proposed, not applied.
- The MCP server returns every failure as a tool error, including unexpected exceptions, and
  the session stays usable.
- An MCP tool no longer outlives Kiro's request timeout. A tool that runs out of time, or that
  Kiro cancels, ends its git process group, ssh included.
- Two writing MCP calls for the same repository no longer run at the same time.
- Closing Kiro, or SIGTERM to the server, ends every git process the server started.

## [0.11.0] - 2026-11-26

### Changed (breaking)

- `steersync fleet` leaves the `~/.kiro` (global) row out of status, push and pull by
  default. `--global` (on `fleet`, `fleet status`, `push` and `pull`) includes it for one run,
  `fleet.include_global: true` always, and `--repo ~/.kiro` names it.

### Changed

- The README is short: install, quick start, how it works and collections, with a
  documentation table. Everything else moved to pages under `docs/` (getting started, fleet,
  Kiro integration, commands, configuration, git hook and merge requests, lint and fixes,
  writing steering, knowledge notes).

## [0.10.0] - 2026-11-26

Kiro V3 only; setup, init and fleet show one plan and ask once; a front matter schema with
new rules; an optional knowledge collection; `steersync lint --fix` with verified fixes; JSON
and SARIF lint output; MCP tools that propose and then apply after one approval.

### Removed

- Support for Kiro V1 (Classic) and V2: steersync supports the Kiro V3 harness only (Kiro
  CLI 3.1.0 or later, Kiro IDE 1.4.86 or later). The V2 reminders, the `acp.agentEngine`
  check, `steersync v3-status`, the `kiro_v3_status` MCP tool, `steersync migrate-hooks`,
  `kiro-hook --engine v2`, the `hook-trigger-alias`, `agent-v2-format` and
  `agent-v2-tool-name` rules and the legacy hook warnings are gone.

### Added

- `steersync doctor --kiro [--json] [--strict]` and the `kiro_check` MCP tool check the
  installation against the minimums in the new `kiro` configuration section
  (`min_cli_version`, `min_ide_version`); `--strict` exits 10 below the baseline.
- `agent-unknown-key` (error in JSON agents, warning in Markdown front matter) against
  `lint.agent_fields`, and `agent-resource-budget` (warning) against `lint.kiro_limits`.
- Configuration: `ux` (`confirm_after_select`, `remember_selection`, `show_undo_hint`) and
  `setup` (`last`, the selection preselected next time, and named `profiles`).
- A front matter schema: Kiro native keys versus one `metadata` map of strings, with
  pydantic models (`steersync.schema`) and `steersync schema export` writing the JSON
  Schemas committed in `schemas/`. New rules: `fm-filematch-comma`,
  `fm-filematch-relative`, `fm-metadata` (against `lint.frontmatter.metadata_fields`, or
  the `.kiro/steersync.meta.yaml` sidecar), `fm-knowledge-in-steering`, `ref-syntax`,
  `ref-unresolved` (line ranges and folders; global steering and `AGENTS.md` resolve from
  their own folder), `steering-ext`, `steering-size`, `steering-dup-rule`, `skill-name`,
  `skill-size`, and `spec-ears` (info) for specs, which get their own `spec` profile.
  Every number is in `lint.budgets`, `lint.kiro_limits` or `lint.spec`.
- A `knowledge` collection for team knowledge notes retrieved through Kiro knowledge bases,
  **off by default** and with a configurable folder (default `.kiro/knowledge`). The note
  schema (`KnowledgeNote`, also in `schema export`), the `knowledge` lint profile with the
  `kn-*` rules (numbers under `lint.knowledge`), stricter `knowledgeBase` checks for agents,
  `init` steps `knowledge.routing` and `knowledge.agent` (templates filled in with the
  folder), and a reminder to run `/knowledge update` after a pull that changed notes.
- `--only` selects the steps it names, so `init --yes --only knowledge` applies them.
- `steersync lint --fix` with `--unsafe-fixes`, `--diff`, `--show-fixes`, `--select`,
  `--ignore` and `--allow-dirty`: safe fixes apply after one backup, unsafe ones need the
  flag or a checkbox choice, and every fix is verified (front matter data, JSON data,
  rendered Markdown via markdown-it-py, references, fenced code, idempotence, no new
  findings) before an atomic write; a failure exits 11 and leaves the file alone. Fixes:
  `file-bom`, `file-eol`, `fm-leading-blank`, `fm-key-case`, `fm-inclusion-case`,
  `json-format` (safe), `fm-inclusion-typo`, `fm-quote-glob`, `fm-filematch-comma`,
  `fm-auto-name`, `fm-move-to-metadata` (ruamel.yaml round trip), `skill-name-case`
  (unsafe); classes in `lint.fix`. `lint.fail_level` sets which severity exits 4.
- Markdown fixes for `lint --fix`: PyMarkdown fix mode on the body only, for the rules the
  installed version reports it can fix (`md-final-newline`, `md-trailing-space`,
  `md-hard-tabs`, `md-ul-style`, `md-hr-style`, `md-fence-style`, `md-heading-space`,
  `md-list-space`, `md-quote-space`, `md-list-indent`; unsafe `md-heading-increment`,
  `md-ol-prefix`, `md-code-style`), and steersync's `md-blanks-around` (safe after
  verification) and `md-blanks-around-lists` (unsafe). Fixes that are safe only while the
  rendered Markdown is unchanged are demoted to unsafe when it would change.
  `pymarkdownlnt` is pinned exactly.
- `steersync lint --format text|json|sarif`: the JSON document (`version`, `findings`,
  `fixes` with their diffs and safety, `summary`) and SARIF 2.1.0 with the rule catalogue
  and each fix as `artifactChanges` with `properties.safety`, validated against the SARIF
  schema in the tests.
- MCP tools `plan_setup`, `plan_fleet`, `apply_plan`, `propose_fixes` and `apply_fixes`:
  propose without writing, then apply after one approval (one elicitation form, or
  `confirm=true` when the client cannot ask), refusing stale plans.

### Changed (breaking)

- Rule ids: `front-matter-position` is `fm-position` (also a byte order mark or a space),
  `front-matter-yaml` is `fm-yaml` (also a front matter that is not a mapping),
  `inclusion-value` is `fm-inclusion`, `filematch-pattern-*` is `fm-filematch-*`,
  `auto-requires-metadata` is `fm-auto-fields`, `unknown-key` is `fm-unknown-key`,
  `file-reference-*` is `ref-unresolved` (now an error), `skill-name-format` and
  `skill-name-mismatch` are `skill-name` (now an error), `skill-body-length` is
  `skill-size`, `steering-always-budget` is `steering-size`. `steering-filematch-prefix`
  and `steering-document-control-key` are folded into `fm-filematch-relative` and
  `fm-unknown-key`. `lint.allowed_extra_keys` moved to `lint.frontmatter.allowed_extra_keys`
  (default empty).
- `fleet push` and `fleet pull` show one plan (a step per repository) and ask once; the
  `Proceed?` questions and the typed `overwrite` word are gone. Overwriting local edits is
  an `overwrite:` step (review, backed up, off unless `--overwrite-local`). `--dry-run` is
  now `--plan`. The interactive overview uses the same plan and one checkbox. Ctrl-C still
  prints the summary and exits 130.
- `steersync setup` and `steersync init` detect everything first, show one plan and ask
  once: one checkbox (enter applies). setup asks one question only when no central
  repository is configured; the branch is no longer asked. Without a terminal, in CI, with
  `--no-input` or `STEERSYNC_NO_INPUT`, they print the plan and exit 2 naming `--yes`;
  `--yes` applies the default selection (never destructive steps), `--plan`/`--dry-run`
  only shows it, `--only`/`--skip`/`--profile`/`--json` shape it. init's step flags are
  answers, so `init --hook` still needs no prompt.
- Every run that writes takes one backup first and ends with
  `Undo with: steersync restore <id>`; `steersync restore` is now a top level command
  (`fleet restore` remains) and also removes files the run created.
- `agent-legacy-key` is an error for keys V3 does not read (`lint.legacy_agent_keys`) and
  names the V3 replacement and `/upgrade-agent`; what `/upgrade-agent` keeps next to
  `permissions` is accepted.
- Non V3 hook triggers are errors (`hook-trigger`), and `*.kiro.hook` files, `when`/`then`
  keys and agent hooks keyed by trigger are `hook-legacy-file` errors.
- `STEERSYNC_NO_V3_REMINDER` is now `STEERSYNC_NO_KIRO_CHECK`; the MCP `doctor_kiro_config`
  report's `harness` field is now `kiro`.

## [0.9.0] - 2026-11-23

### Changed

- Merge requests read as a summary: the commit message, which GitLab shows as the
  description, is Markdown with a table of added, updated and deleted files per
  collection, the lint errors that were proposed anyway, every file folded away under
  "All N files", and the source repository, base commit and steersync version. The API
  path and `steersync mr` use the same text.
- The title is `Kiro config: <group>/<project> (<N> files, <user>)`; push options use the
  new `{title}` placeholder (`merge_request.title={title}`).
- **Breaking:** `push -m` is now the reason shown above the summary, instead of replacing
  the whole commit message.

### Fixed

- A domain joined login (`jdoe@corp.example.com`, `CORP\jdoe`) gives the user `jdoe` in
  branch names and titles, instead of `jdoe-corp-example-com`.

## [0.8.0] - 2026-11-23

### Changed

- Only a possible secret (a `forbidden-*` pattern, or a literal value in `mcp.json`) stops
  a push. Every other lint error, such as invalid front matter or an invalid hook, is
  printed as "pushing anyway" and the files are synced as they are. `steersync lint` still
  exits 4 on any error.
- **Breaking:** the per file size limit is removed, with `lint.max_file_bytes` and the
  collection `max_file_bytes` setting: a large spec or plan is synced like any other file.
  `sync.max_total_bytes` still caps a whole sync.

### Fixed

- `steersync lint` no longer warns that the session hook and MCP server are missing when
  `steersync setup` installed them in `~/.kiro` (also when the MCP server has another name
  but runs steersync); the advice now points at `steersync setup`.
- Invalid front matter caused by a value containing `: ` names the key and file line and
  shows the quoted fix, instead of PyYAML's "mapping values are not allowed in this context".
- The fleet table keeps repository and project names on one line whenever the terminal is
  wide enough; they used to fold at 40 and 30 characters.

## [0.7.1] - 2026-11-22

### Fixed

- An SSH connection that timed out in ssh's own `ConnectTimeout` ("Connection to ... port
  22 timed out"), "No route to host" and "Network is unreachable" are now retried as
  transient network errors instead of failing at once.
- git error messages no longer end with git's generic "Could not read from remote
  repository ... Please make sure you have the correct access rights" advice; the retry
  line and the error show the actual cause.
- `steersync fleet` commands print warnings in the steersync log format, and only warnings
  and errors by default (`--log-level` still applies).

## [0.7.0] - 2026-11-22

### Added

- `steersync fleet`: every repository on the machine at once. `fleet status` shows, per
  repository, what is to push and to pull, conflicts, open proposals and offline remotes,
  with a stable `--json` document; each central repository is refreshed once per run.
  `fleet push` and `fleet pull` act on a chosen set (`--repo`, `--state`, `--all`), one
  merge request per repository, and one failure never stops the rest (exit code 5, with
  the command to rerun each failure). On a terminal, bare `steersync fleet` is an
  interactive overview with details, push, pull and refresh.
- A registry of repositories in `$XDG_STATE_HOME/steersync/workspaces.json`, filled in by
  `pull`, `push`, `status`, `init`, `setup` and the MCP server; `fleet scan`, `add`,
  `remove`, `list` and `prune` manage it.
- `fleet pull --overwrite-local` replaces local edits only after a typed confirmation and a
  verified backup (copy, manifest of hashes and modes, verification, and a recheck of the
  originals just before writing); `fleet restore` puts the files back. `steersync pull
  --force` takes the same backup.
- `fleet doctor [--repair]` checks the registry, work trees, sync records, cache clones,
  cache locks and backups, and applies only safe repairs.
- The read only `fleet_status` MCP tool.
- GitLab API calls retry 429, 502, 503, 504 and a transient 404 with backoff, honour
  `Retry-After` and print each retry (`gitlab.retries`, `gitlab.retry_statuses`,
  `gitlab.retry_backoff_seconds`, `gitlab.retry_max_backoff_seconds`,
  `gitlab.retry_not_found`). Creating a merge request is idempotent across retries. 401,
  403 and 404 errors name the likely cause.
- A `fleet` configuration section: `scan_max_depth`, `max_workers`,
  `refresh_max_age_seconds`, `backup_keep_days`, `backup_max_bytes`.
- rich and questionary are dependencies (rich 14 and 15 are supported); they load only for
  `fleet` commands.

### Changed

- The workspace sync record moved from `.kiro/steersync.lock.json` to
  `<git dir>/steersync/lock.json`, outside the work tree, so it never shows in
  `git status`. An existing record is moved there by the first command that reads it, so
  upgrading keeps the last sync state. The `paths.workspace_lock` setting no longer has an
  effect; a configuration that still sets it loads with a warning.
- **Breaking:** `steersync init` no longer writes the Kiro session hook and MCP entry into
  the repository's `.kiro` by default, because `steersync setup` installs both once in
  `~/.kiro`. Use `steersync init --kiro` to commit them per repository.
- Sync records carry `schema_version: 2`; records with the older `version: 2` key still
  load.
- Git and GitLab share one retry loop (`steersync.retry`), and every retry is printed with
  its reason and delay.
- The README starts with installation and a quick start; the details follow, and every
  link is absolute so the page renders on PyPI.

### Fixed

- A damaged sync record or registry is set aside as `*.corrupt-<time>` with a warning and
  treated as absent, instead of failing the command.
- A Windows checkout with CRLF line endings is no longer reported as locally modified: text
  files are hashed with line endings normalised.

## [0.6.1] - 2026-11-22

### Fixed

- The advisory ty type check flagged `setup_mcp_entry`; the environment map is now built
  without a type ignore.

## [0.6.0] - 2026-11-22

### Added

- `steersync setup`: guided setup with no file to edit by hand. It checks git; takes the
  central repository as a GitLab page address or clone URL and verifies it with
  `git ls-remote` (SSH first, then HTTPS, with a concrete next step when neither answers);
  offers the repository's default branch (`master` when it cannot tell) and confirms it
  exists; offers to sync extra `.kiro` folders such as `notes` and `plan`; saves
  `~/.config/steersync/config.yaml`; adds the MCP server to `~/.kiro/settings/mcp.json`
  only when no server there runs steersync under any name, leaving every other server as it
  is, with a backup and a read back check; adds a global Kiro session hook; and prepares the
  current repository. Safe to run again; `--yes` and flags make it scriptable.
- `steersync init` skips the workspace session hook and MCP entry when `~/.kiro` already
  provides them, so nothing runs twice.

## [0.5.8] - 2026-11-22

### Fixed

- Installing from a package mirror failed with "No matching distribution found for
  pydantic<3,>=2.14.4": the dependency floors had been raised to the newest releases. They
  are now the oldest versions steersync works with: click 8.2, pydantic 2.12,
  python-frontmatter 1.1, PyYAML 6.0.3 and pymarkdownlnt 0.9.40 (the first releases with
  Python 3.14 support where that applies). A new CI job runs the whole suite against exactly
  those versions.

## [0.5.7] - 2026-11-22

Found by running the README guide against a real GitLab.com project: push options opened
merge requests !1 (seed), !2 (pre-push hook of a teammate) and !3 (global scope).

### Fixed

- git over SSH could hang for minutes when port 22 was blocked or a connection stalled: the
  default `GIT_SSH_COMMAND` now sets `ConnectTimeout` and keepalives, and a timed out git
  command takes its ssh child down with it instead of leaving it running.
- README step 7: `git rm -r --cached` without `--ignore-unmatch` refused the whole command
  when one listed directory had nothing tracked. `steersync init` now prints the exact
  command for the directories that hold tracked files.
- The V3 reminder told machines already on V3 to switch `chat.agentEngine`; it now lists
  only the steps that apply, naming the agent folders to upgrade.

### Added

- README troubleshooting, including SSH over port 443 (`altssh.gitlab.com`) for networks
  that block port 22.

## [0.5.6] - 2026-11-22

### Added

- README: a step by step guide for adopting steersync where projects already have Kiro files
  on GitLab: creating the central repository, a committed `.kiro/steersync.yaml`, checking
  what exists, seeding the central repository with the first push, choosing whether the
  project keeps tracking its `.kiro/` files, onboarding teammates and the `~/.kiro` scope.

### Fixed

- An empty central repository (a new GitLab project without a first commit) stopped every
  command with git's "Remote branch main not found in upstream origin". The error now says
  to create the project with a README or push one commit, or to set `remote.default_branch`.

## [0.5.5] - 2026-11-22

### Fixed

- The MCP server failed with "unsupported remote URL: ${STEERSYNC_REMOTE}" when started by
  Kiro: the rendered mcp.json forwards `${VAR}` placeholders, and Kiro passes them through
  literally when the variable is unset or not approved. The server now ignores any variable
  whose value is still an unexpanded `${NAME}`, so the configured remote, proxy, SSH agent
  and GitLab token are not replaced by placeholder text. Found by an end to end push from a
  Kiro chat.

## [0.5.4] - 2026-11-22

### Fixed

- The project slug came from the URL after `url.<base>.insteadOf` rewriting, so a mirror or
  protocol rewrite in git configuration made steersync sync the wrong project directory
  (`kiro-config/demo/...` instead of `kiro-config/acme/demo/...`). The slug now comes from
  the configured remote URL, and the rewritten URL a pre-push hook receives is mapped back to
  its remote. Found by an end to end lifecycle test.
- A push refused for lint errors now lists the files and rules (up to ten) instead of only
  the count.
- The release workflow retries the provenance attestation once when Sigstore's transparency
  log returns a transient error.

## [0.5.3] - 2026-11-22

### Fixed

- The Kiro `SessionStart` hook now runs steersync through `uvx --python ">=3.14"` pinned to
  the installed version, instead of whatever `steersync` comes first on `PATH`. An end to
  end test found a stale 0.3.0 install there that rejected `--quiet`, so the session pull
  silently never ran. Run `steersync init` again to update the hook.

### Added

- `steersync doctor`, `steersync v3-status` and the `kiro_v3_status` MCP tool report
  `chat.enableWorkflows`: synced workflow recipes load only when it is on.
- `[tool.uv] required-version = ">=0.13"`.

## [0.5.2] - 2026-11-22

### Fixed

- The MCP server entry written by `steersync init` did not start in Kiro on machines whose
  default uv Python is older than 3.14: uvx resolved `steersync[mcp]` with that interpreter,
  failed, and Kiro reported "Connection closed". The entry now passes `--python ">=3.14"`.
  Found by an end to end test with Kiro CLI 3.5.
- `steersync init` wrote `/.kiro/settings/` to `.git/info/exclude` twice.

## [0.5.1] - 2026-11-22

### Added

- V3 detection reads `acp.agentEngine`, the harness `kiro-cli acp` starts for editor and IDE
  integrations, and reminds when it is still `v1` or `v2`.
- The MCP server sends cache hints: the tool list and server description may be cached for
  an hour and shared (`ttlMs`, `cacheScope: public`).

### Changed

- Rule enumerations checked against the Kiro documentation and the harness bundled with Kiro
  CLI 3.5: the `evaluate` permission effect and the `workflow` and `sessions` capabilities
  are accepted; every hook trigger alias the harness maps is recognised (`fileEdited`,
  `promptSubmit`, `agentStop`, `userTriggered`, `AfterFileEdit`, ...) and `migrate-hooks`
  uses the same map; the documented workflow limits (50 `step` nodes, 8 levels) are errors
  and count only `step` nodes; `acp.agentEngine`, `auth.portalUrl`, `chat.uiMode`,
  `chat.screenReader` and `chat.terminalTitle` are rejected in a workspace `cli.json`.
- Development dependencies are split into the PEP 735 groups `test`, `lint` and `security`
  (`dev` includes all three); each CI job installs only its group.

### Fixed

- `permissions.rules[].effect: evaluate` was reported as an error.

## [0.5.0] - 2026-11-22

### Added

- MCP tools return typed pydantic reports, published as each tool's output schema and
  returned as structured content. Failures come back as tool results with `isError` set
  rather than `"ok": false` payloads. Pull and push send progress notifications. A forced
  pull asks the user through elicitation (multi round trip requests on 2026-07-28) when the
  client supports it, and otherwise needs `confirm: true`. Arguments carry descriptions in
  the input schema. New `doctor_kiro_config` tool.
- The tool logic moved to `steersync.mcp_tools`, which does not import `mcp`; `steersync
  mcp` prints the `uvx --from "steersync[mcp]"` command when the extra is missing.
- Windows: local remotes given as drive or UNC paths (`C:\repos\central.git`) are
  recognised as local paths instead of an SCP style host named `C`, and CI runs the test
  suite on Windows.
- Property based tests (hypothesis) for path containment, change plans and every lint
  profile on arbitrary input, and golden file tests for every default collection.

### Changed

- mypy runs with the pydantic plugin.

### Fixed

- Lint rules crashed with `TypeError` on JSON values that are lists or objects where a
  string enumeration was expected (a workflow node `type`, a permission `effect`, a hook
  `trigger` in the best practice checks); they now report a finding.

## [0.4.0] - 2026-11-22

### Added

- Collections for the rest of the committable Kiro configuration (Kiro IDE 1.5, Kiro CLI 3.5):
  `workflows` (`.kiro/workflows/*.workflow.{json,yaml,yml}` and `~/.kiro/workflows`),
  `sandbox` (`.kiro/settings/sandbox.json`), `kiroignore` (`.kiroignore` at any depth and
  `~/.kiro/settings/kiroignore`) and the opt in `cli-settings` (`.kiro/settings/cli.json`).
  `agents-md` now syncs nested `AGENTS.md` files, and `specs` syncs every file in a spec
  directory (`bugfix.md`, metadata), not only markdown.
- Schema rules (`steersync.kiro_rules`): hooks need `version: "v1"` and a matching
  `action.command` or `action.prompt`; integer timeouts; `confirm` only on `Stop` command
  hooks; the `SessionEnd`, `PermissionRequest`, `PreCompact` and `PostCompact` triggers, with
  CLI 2.x camelCase names flagged. Agents: V2 format (`toolsSettings` or `allowedTools`
  without `permissions`) is an error because Kiro rewrites such files on load, plus checks
  for `permissions.rules`, 2.x tool names, `use_aws`, `toolAliases`, `keyboardShortcut`,
  resource schemes, home directory paths and inline V3 hooks, for JSON and Markdown agents.
  `mcp.json`: literal secrets in `env`, `headers` and `oauth.clientSecret`, `oauth.mode`,
  `clientMetadataUrl`, timeouts. `sandbox.json`, workspace `cli.json`, workflow recipes
  (node types, unique ids, `repeat` limits, join policies, depth and size) and
  `.kiroignore` syntax.
- Kiro CLI V3 harness detection: `steersync v3-status`, a harness section in `doctor`, the
  `kiro_v3_status` MCP tool and a once a day reminder from the session hook. Uses only
  `kiro-cli --version` and `kiro-cli settings`, never a chat session.
- `steersync migrate-hooks` converts `*.kiro.hook` files and CLI 2.x inline agent hooks into
  standalone `.kiro/hooks/*.json` files (dry run by default).
- The `steersync-mcp` entry point, MCP tool titles and read only, destructive and idempotent
  annotations, server version and title, `confirm` for a forced pull, and logs on stderr.

### Changed

- The rendered `mcp.json` entry runs `uvx --from "steersync[mcp]==<version>" steersync mcp`
  (the previous `uvx steersync mcp` lacked the `mcp` extra) and auto approves the read only
  tools.
- Collections may share a directory when each selects its files by literal name and the
  names do not overlap. Hidden files are synced when a pattern names them literally, and
  excluded trees such as `node_modules` are no longer walked.
- Dependency floors: click 8.5.1, pydantic 2.14.4, PyYAML 6.0.4, pymarkdownlnt 0.9.42,
  hatchling 1.33, pytest 9.2, ruff 0.17.6, bandit 1.9, pip-audit 2.10. pytest uses its
  native TOML configuration, coverage must stay at 90 per cent, CI also tests Python 3.15
  and runs ty as an advisory check, and `from __future__ import annotations` is gone
  (Python 3.14 defers annotations).

### Fixed

- The Kiro session hook command `steersync pull --quiet --best-effort` failed with "No such
  option: --quiet"; `pull` now accepts `-q/--quiet`.
- `steersync lint FILE` crashed for a file outside the repository, and
  `steersync lint --profile P DIR` used the steering file patterns for every profile.

## [0.3.0] - 2026-10-13

### Added

- Two more collections from the Kiro configuration scopes: `prompts` (`.kiro/prompts` and
  `~/.kiro/prompts`, the saved prompts that become slash commands) and `agents-md` (the
  `AGENTS.md` at the repository root). Legacy `.kiro.hook` files are picked up by the hooks
  collection and flagged.
- Best practice validation. Every collection profile now reports warnings taken from the Kiro
  documentation (steering file naming and `auto` descriptions, the `globs` key, always on
  context budget, missing foundation files, agent tool wildcards and startup globs, inline
  agent hooks on CLI 3.0, hook timeouts and legacy schemas, skill name and description
  limits, machine specific paths in `mcp.json`, prompt name length) plus the `settings` and
  `prompt` profiles. Warnings never block; thresholds live under `lint.practice_limits` and
  `lint.practices: false` turns them off. The rules are listed in `docs/validation.md`.
- `steersync init` writes the Kiro `SessionStart` hook and registers the steersync MCP server
  in `.kiro/settings/mcp.json` (other servers kept, an existing entry left alone), so a Kiro
  session in any repository refreshes and loads the configuration without being asked.
  `steersync lint` warns when either piece is missing.
- GitLab merge requests through the REST API: `steersync mr` and the `raise_merge_request`
  MCP tool open or find the merge request for the proposal branch, `push` confirms or creates
  it and prints the URL when the token is present. The token comes from `GITLAB_TOKEN` (name
  configurable with `gitlab.token_env`); `gitlab.api_url`, `gitlab.project` and
  `gitlab.target_branch` are derived from `remote.url` and `remote.default_branch` unless set.
- `push` and `status` list other proposal branches of the same project still on the central
  remote and warn about them (`branch.warn_existing`).
- Offline fallback: when the central repository is unreachable and a cache clone exists,
  `pull` and `status` apply the cached default branch and say so (`sync.offline_fallback`).
  `pull --best-effort` runs with the hook time budget.
- Automatic releases: merging a pull request to `main` computes the version from a
  `release:*` label, a Conventional Commits title prefix or the Unreleased changelog section,
  commits the changelog and version bump, publishes to PyPI and creates the tag and GitHub
  release in the same run (`scripts/prepare_release.py`).

### Changed

- Proposal branches are named `kiro-config/{project}/{user}-{hash}`; `{user}` now prefers the
  operating system user name (letters, digits and dashes), then the git email, then the git
  name (`branch.user_from`). The template must keep `{project}` and `{hash}`.
- MCP tools are named by intent and described for the agent: `pull_kiro_config`,
  `push_kiro_config`, `raise_merge_request`, `diff_kiro_config`, `validate_kiro_config` and
  `list_kiro_collections` replace `pull_steering`, `push_steering`, `diff_steering` and
  `lint_steering`. The rendered `mcp.json` entry forwards the GitLab token variable.
- `pull` logs the central content's lint errors and a one line count of warnings instead of
  every warning.

## [0.2.0] - 2026-10-12

### Added

- Collections: the whole `.kiro/` layout is synced, not only steering. The packaged defaults
  define `steering`, `specs`, `skills` (with execute bits preserved on scripts), `agents`,
  `hooks` and `settings` (`lsp.json`, `mcp.json`); each maps a workspace directory, an
  optional global directory and a central directory, with include and exclude globs, an
  optional depth limit, a lint profile and a per collection size limit. Collections are
  configured in YAML, can be disabled, and new ones need no code.
- `--collection NAME` (repeatable) on `pull`, `push`, `status` and `lint`, and
  `steersync config collections` to list the resolved directories. The MCP tools accept a
  `collections` list.
- Lint profiles: `markdown`, `skill` (`SKILL.md` must carry `name` and `description`, name
  should match its directory), `agent`, `hooks` (schema and trigger names), `json` and
  `generic` (binary assets allowed, secrets still scanned), next to the existing `steering`
  rules. `steersync lint` validates every collection with its profile; `--profile` applies one
  to explicit paths.
- `docs/central-layout.md` describes a full `.kiro/` tree in the central repository.

### Changed

- **Central repository layout.** Each collection lives in its own directory:
  `global/steering/`, `projects/<slug>/steering/`, `projects/<slug>/specs/` and so on.
  Repositories created with 0.1 must move their files into `steering/`; `pull` and `status`
  warn while files are still found directly under `global/` or `projects/<slug>/`.
- Lock files are version 2 and record hashes per collection. Version 1 files are read as the
  steering collection and upgraded on the next pull. Pulling a subset of collections keeps the
  lock entries of the others.
- `paths.workspace_steering` and `paths.global_steering` are deprecated in favour of
  `collections.steering.workspace_path` and `collections.steering.global_path`; the old keys
  still load with a warning.
- `steersync init` excludes every synced workspace directory from the project repository
  unless a collection sets `git_exclude: false`.
- Push plans, JSON output and the MCP results are keyed by collection; push plan paths carry
  the central directory prefix (`steering/api.md`). One push proposes every selected
  collection in a single branch and commit.
- File discovery returns paths sorted by relative path, independent of directory walk order.

- Releases publish to PyPI through trusted publishing with PEP 740 attestations. The
  release jobs now live in `ci.yml`, the workflow the PyPI publisher is registered for, and
  run after the normal CI jobs on `main` when the package version has no release yet; the
  separate `Release` workflow is gone. PyPI rejects attestations produced from a reusable
  workflow, which is why the earlier split between `release.yml` and `ci.yml` could not
  publish. The GitHub release attests and attaches the very files that went to PyPI
  instead of building a second time. The `PUBLISH_TO_PYPI` variable is gone.

### Fixed

- A server that rejects push options also closes the connection, which the retry logic
  treated as a network fault; each proposal to such a server ran two needless retries with
  backoff before the push without options. The rejection is now recognised as permanent.

## [0.1.0] - 2026-10-10

### Added

- `steersync pull` applies global and per project steering from a central git repository,
  keeps locally modified files unless `--force` is given, prunes files removed centrally and
  records what it wrote in a lock file so later pulls can tell local edits from stale copies.
- `steersync push` proposes workspace or global steering as a content hashed branch with
  GitLab merge request push options, dedupes identical proposals and falls back to a plain
  push when the server does not accept push options.
- `steersync status`, `lint`, `doctor`, `config show|validate|default`.
- `steersync init` writes `.git/info/exclude` entries and an optional configuration file,
  and `steersync install-hook` installs a chaining pre-push hook without touching
  `core.hooksPath`.
- `.pre-commit-hooks.yaml` exposing `steersync-push` (pre-push) and `steersync-lint`.
- `steersync kiro-hook` renders Kiro CLI 2.x `agentSpawn` and V3 `SessionStart` hooks and
  `steersync mcp-config` renders an `mcp.json` fragment.
- Optional MCP stdio server (`steersync[mcp]`) exposing `pull_steering`, `push_steering`,
  `diff_steering` and `lint_steering`.
- Lint rules for Kiro front matter, file size, UTF-8, level one headings, `#[[file:]]` and
  `#[[folder:]]` references, secret patterns and pymarkdown style checks.
- Layered YAML configuration with environment overrides and strict pydantic validation.
- CI pipeline with ruff, mypy strict, pytest with coverage gate, bandit, pip-audit, CodeQL,
  wheel smoke test, Dependabot and a tag driven release workflow with build provenance and
  PyPI trusted publishing.
- GitHub releases carry the wheel, the sdist and a `SHA256SUMS` file with build provenance
  attestations. Releases run the full CI gate first and no longer depend on PyPI being set
  up; publishing to PyPI is enabled with the `PUBLISH_TO_PYPI` repository variable.
- Releases are driven by `__version__`: merging a version bump to `main`, or running the
  `Release` workflow manually, creates the annotated tag and the release, so nobody needs
  permission to push tags.
- CI lints every workflow with actionlint and shellcheck.
- `pull --best-effort` warns and exits 0 on failure; the generated Kiro hooks use it.
- Repository description, homepage and topics are kept in `.github/repository.yml` and
  applied by a workflow when a `REPO_ADMIN_TOKEN` secret is configured.

### Security

- Symlinks in central repository content are never followed, so a link such as
  `global/x.md -> ~/.ssh/id_rsa` cannot copy local secrets into steering or back upstream.
- Git hooks never run inside the cache clone, for any operation.
- The cache directory is created with mode 0700.
- Lock files never store credentials from the remote URL, and a remote URL with an embedded
  password triggers a warning.
- git subprocesses never inherit standard input, which protects the MCP stdio protocol stream.
- Every GitHub Action and pre-commit hook is pinned to a commit SHA, and CodeQL also analyses
  the workflows. Pull requests can run dependency review once the Dependency graph is enabled
  and the `DEPENDENCY_REVIEW` repository variable is set.

### Reliability

- An exclusive lock serialises processes that share a cache clone (`sync.lock_timeout_seconds`).
- Network operations retry transient failures with exponential backoff and jitter
  (`git.retries`, `git.retry_backoff_seconds`, `git.retry_max_backoff_seconds`).
- A corrupt or half written cache clone, or a stale `index.lock`, is repaired automatically.
- A failed push always returns the cache clone to a clean default branch.
- Pre-push hook runs use a bounded git timeout (`hook.timeout_seconds`) and never block the
  push on any unexpected error unless strict mode is enabled.
- Central and local content is checked against `sync.max_files` and `sync.max_total_bytes`.
- Synced files are written with mode 0644 instead of 0600.
- The console entry point turns unexpected errors into a one line message and exit code.
- Tests run on Linux and macOS.
