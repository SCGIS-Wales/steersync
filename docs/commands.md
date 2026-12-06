# Commands

Every command, its options and the exit codes.

| Command | Purpose |
|---|---|
| `steersync setup [--remote URL] [--branch NAME] [--no-mcp] [--no-session-hook] [--no-project]` plus the plan options | One plan for the machine and the current repository, one approval; safe to repeat. |
| `steersync pull [--force] [--dry-run] [--no-global] [--no-workspace] [--strict] [--best-effort] [-c NAME] [--json]` | Apply central collections locally. `--best-effort` warns and exits 0 on failure. |
| `steersync push [--dry-run] [--scope global] [--no-lint] [-m WHY] [-c NAME] [--json]` | Propose local collections centrally in one branch; `-m` adds your reason to the merge request. `--from-hook` is used by git hooks and never blocks the push unless strict. |
| `steersync status [-v] [--global] [--no-lint] [-c NAME] [--json]` | A summary of the current repository: its state, one line per collection with changes to push, to pull or changed on both sides, the open proposals, the lint counts and the next step. `-v` lists the files, the proposal branches and the lint findings. `--global` adds `~/.kiro`. `--json` prints the full plans per collection. With a GitLab token it shows each proposal's merge request (open, merged, closed) and says `steersync pull` once one is merged. |
| `steersync lint [PATHS] [-c NAME] [--profile P] [--format text\|json\|sarif] [--fix] [--unsafe-fixes] [--diff] [--show-fixes] [--select ID] [--ignore ID] [--allow-dirty]` | Validate every collection with its profile, or explicit paths; `--fix` repairs what is safe (see [Fixing lint findings](https://github.com/SCGIS-Wales/steersync/blob/main/docs/lint.md#fixing-lint-findings)). |
| `steersync mr [--branch NAME] [--title T] [-c NAME] [--json]` | Open, or find, the GitLab merge request for the pushed proposal branch. Needs the token in `GITLAB_TOKEN` (configurable). |
| `steersync init [--write-config] [--hook] [--no-exclude] [--kiro] [--mcp-command PATH]` plus the plan options | Prepare a repository: excludes and git hook; `--kiro` also writes the Kiro session hook and MCP server entry into its `.kiro`. The step flags are answers, so with any of them nothing is asked. |
| `steersync restore [STAMP] [--list] [--repo PATH] [--yes]` | Undo a run: put back what setup, init or a forced pull changed, and remove what it created. Files edited since are backed up first, so the restore can be undone too. |
| Plan options | `-y/--yes`, `--no-input`, `-f/--force`, `--plan`/`--dry-run`, `--only ID`, `--skip ID`, `--profile NAME`, `--json`. |
| `steersync install-hook [--force]` | Install or update the chaining pre-push hook. |
| `steersync kiro-hook [--write]` | Render the Kiro V3 hook that runs `steersync pull --quiet` at session start. |
| `steersync mcp-config [--command uvx] [--remote URL]` | Render an `mcp.json` fragment. |
| `steersync mcp` (or `steersync-mcp`) | Run the MCP stdio server. |
| `steersync schema export [--kind K]... [--out DIR]` | Write the JSON Schemas of steering, skill, agent and hook files; `--kind config` the schema of steersync's own config files, which the config files steersync writes name for editors. |
| `steersync config show\|validate\|default\|collections` | Inspect configuration and the resolved collection directories. |
| `steersync doctor [--check-update]` | Report git version, resolved paths, remote, project slug, the Kiro CLI harness and the steersync versions Kiro starts. `--check-update` also asks the package index for the newest release. `--bundle [PATH]` writes a redacted support zip (config, versions, checks) and prints a correlation id to quote. It also checks path and git edge cases: central names that differ only by case or Unicode form, Windows paths over 260 characters without `core.longpaths`, linked worktrees, submodules, `core.hooksPath` hook managers and `GIT_DIR`/`GIT_WORK_TREE`; a warning prints a `fix:` line and never changes the exit code. `--json` prints these checks. |
| `steersync fleet [--plain]` | Every registered repository. On a terminal, a full screen application: select rows, press `p` to push or `l` to pull. With `--plain`, `ui.mode: plain`, a pipe, `TERM=dumb` or `CI` set, the status table. |
| `steersync fleet status [--json] [--refresh\|--no-refresh] [--state S] [--global]` | The table, or the stable JSON document. `~/.kiro` is shown only with `--global` (or `fleet.include_global: true`). |
| `steersync fleet push [--repo PATH]... [--state S]... [--all] [--global]` plus the plan options | Propose several repositories, one merge request each; one plan, one approval. |
| `steersync fleet pull [--repo PATH]... [--state S]... [--all] [--overwrite-local] [--global]` plus the plan options | Pull several repositories; local edits are kept unless an `overwrite:` step is selected (`--overwrite-local` preselects it; verified backup first). |
| `steersync fleet restore` | The same as `steersync restore`. |
| `steersync fleet scan ROOTS... [--max-depth N] [--no-add]`, `fleet add\|remove\|list\|prune` | Manage which repositories are registered. |
| `steersync fleet doctor [--repair] [--json]` | Check the registry, work trees, sync records, cache clones, locks and backups. |
| `steersync new steering\|skill\|agent\|hook\|prompt NAME [--global] [--force]` | Write a new file that passes `steersync lint`. For steering, `--inclusion always\|fileMatch\|manual\|auto` (asked on a terminal, `manual` otherwise), `--pattern` for fileMatch and `--description` for auto. A skill also gets `evals/triggers.json`. An existing file is replaced only with `--force` (exit 2 otherwise). |
| `steersync budget [--global] [--json] [--max-always N]` | Estimated tokens (characters / 4) of steering, skills, agents and AGENTS.md, and what Kiro loads on every request. Flags large always loaded files and skills. Exits 4 only above `--max-always`. |
| `steersync explain ID [--json]`, `steersync explain --list` | Explain a lint rule id (`fm-yaml`, `markdown-MD009`), a fix id or an exit code: what it checks, why, a bad and a good example, and the fix that repairs it. An unknown id exits 2 and suggests close matches. |
| `steersync import [--from claude\|cursor\|copilot\|agents-md] [PATH...] [--dry-run] [-y] [--force]` | Convert another agent's rules into `.kiro/steering/` with a fitting inclusion mode. Without `--from`, lists every source found. AGENTS.md is converted only with `--from agents-md`, because steersync already syncs it. |
| `steersync export --to power DIR [--name N]`, `steersync export --to agents-md FILE` | Write the workspace's Kiro content as a Kiro power (`plugin.json`, `dev.kiro/steering/`, `skills/`, `mcp.json`; refused if `mcp.json` holds a literal secret), or the always included steering as one AGENTS.md. |
| `steersync search TEXT [-c NAME] [--global\|--project SLUG] [--json]` | Find text in the central repository, ignoring case. |
| `steersync show CENTRAL_PATH [--json]` | Print a central file with its collection, scope, last change and the projects that receive it. |
| `steersync why FILE [--json]` | Where a local Kiro file comes from, the commit it was pulled at, and whether it is unchanged, edited or local only. No network. |
| `steersync completion bash\|zsh\|fish [--install]` | Print or install a static completion script. For zsh add `fpath=(~/.zfunc $fpath)` and `compinit` to `~/.zshrc`. |
| `steersync ci mr [--base SHA] [--target-ref REF] [--source-branch NAME] [--out DIR]` | The CI gate for a merge request on the central repository: scope, layout, junk files, secrets, lint and format, Kiro limits, behind the target or conflicting, duplicates and quality scores. Settings come from `steersync-ci.yaml` on the target branch, never from the proposal; fork merge requests are refused. Writes `summary.json`, `junit.xml`, `gl-code-quality.json`, `lint.sarif`, `scores.json`, `duplicates.md` and `fixes.diff`. Exits 20 (scope, layout, junk or secret), 21 (behind or conflicting), 22 (exact duplicate), 4 (lint) or 0. Defaults come from GitLab's `CI_MERGE_REQUEST_*` variables. |
| `steersync ci report --summary reports/summary.json --mr IID [--artifacts-url URL] [--token-env KIRO_GATE_REPORT_TOKEN]` | Create the gate's summary note on the merge request once, then update it in place; set the `kiro-gate::passed` or `kiro-gate::failed` label, and `kiro-gate::overlap` while another open proposal for the same project changes the same files. Exits 9 on a GitLab failure (the pipeline job is allowed to fail). |
| `steersync ci main [--out DIR]` | The gate over the whole default branch after a merge: layout, junk, secrets, Kiro limits, lint, exact duplicates and scores. Same reports and exit codes as `ci mr`. |
| `steersync ci catalogue [--out DIR] [--ref REF]` | Publish `INDEX.json`, `INDEX.md` and `scores.json`: every Kiro file with its scope, project, collection, title, description, inclusion mode, size, score and last change. |
| `steersync ci open-issue --pipeline URL [--summary FILE] [--token-env KIRO_GATE_ADMIN_TOKEN]` | Open one issue labelled `kiro-gate-main-red` when the default branch fails, or add a note to the one already open. |
| `steersync ci housekeeping [--report FILE] [--dry-run] [--token-env KIRO_GATE_ADMIN_TOKEN]` | Scheduled clean up of open proposals: close those a newer proposal of the same user and project supersedes, warn those idle for `housekeeping.stale_days` (note and `kiro-gate::stale` label), close those still idle after `close_after_days`, and remove the label when a proposal is active again. Writes a Markdown report of every action; exits 9 when GitLab fails. See [the CI gate](ci-gate.md). |

Global options: `--config PATH`, `--log-level`, `--log-format text|json`, `--quiet`.
`steersync --version` prints the installed version. `pull`, `push`, `status` and `mr` also
take `--remote-url URL`, the project's own remote, from which the project slug is derived
(the pre-push hook passes it); without it the slug comes from the repository's `origin`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success (also `--best-effort` failures, which only warn). |
| 1 | Unexpected error, or a plan the user cancelled. |
| 2 | Configuration error, a command line usage error, or input needed in a run that cannot prompt (the message names `--yes`). |
| 3 | git failed. |
| 4 | Lint findings at or above `lint.fail_level` (default `error`) remain, or `lint --diff` found fixes to make. |
| 5 | Conflicting changes, a backup that could not be taken, a plan step that failed, or a `fleet` command (or `status`) where at least one repository failed. |
| 6 | A path escaped the directory it must stay in. |
| 7 | Central content exceeds the safety limits. |
| 8 | Timed out waiting for another steersync process. |
| 9 | GitLab API error or missing token. |
| 10 | Too old: `doctor --kiro --strict` found the machine or its agents below the supported V3 baseline, or a push found that the central repository needs a newer steersync (`min_client`). |
| 11 | `lint --fix`: a fix failed verification; that file was left untouched. |
| 20 | `ci mr`: a change outside the proposal's own folder, a file outside every collection, a junk file (symlink, submodule, executable, binary, too large) or a secret. |
| 21 | `ci mr`: the proposal is behind the target branch, or a trial merge conflicts. |
| 22 | `ci mr`: an exact duplicate of another file (with `duplicates.exact: gate`). |
| 130 | Interrupted (Ctrl-C); a `fleet` summary still lists what completed. |
