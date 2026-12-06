# Configuration

The configuration file, collections, and how sync stays safe.

## Configuration

Configuration is layered: packaged defaults, then one YAML file, then environment variables.
The file is found in this order: `--config`, `$STEERSYNC_CONFIG`, `<repo>/.kiro/steersync.yaml`,
`$XDG_CONFIG_HOME/steersync/config.yaml` (default `~/.config/steersync/config.yaml`). See
[`steersync.example.yaml`](https://github.com/SCGIS-Wales/steersync/blob/main/steersync.example.yaml) for every key and `steersync config default`
for the packaged defaults.

| Variable | Overrides |
|---|---|
| `STEERSYNC_REMOTE` | `remote.url` |
| `STEERSYNC_DEFAULT_BRANCH` | `remote.default_branch` |
| `STEERSYNC_CACHE_DIR` | `paths.cache_dir` |
| `STEERSYNC_GIT_BINARY` | `git.binary` |
| `STEERSYNC_LOG_LEVEL`, `STEERSYNC_LOG_FORMAT` | `logging.*` |
| `STEERSYNC_STRICT` | `hook.strict` |
| `STEERSYNC_GITLAB_API_URL`, `STEERSYNC_GITLAB_PROJECT` | `gitlab.api_url`, `gitlab.project` |
| `GITLAB_TOKEN` (name set by `gitlab.token_env`) | Token with the `api` scope for merge requests, and for git over HTTPS with `git.https_token_auth: true` |
| `KIRO_HOME` | Location of `~/.kiro`, as honoured by kiro-cli |
| `XDG_STATE_HOME` | Where the fleet registry, backups and learned progress timings live (`$XDG_STATE_HOME/steersync`, default `~/.local/state/steersync`) |

Unknown keys, invalid patterns, unsafe paths and malformed push options are rejected at load
time with a precise message. The pre 0.2 keys `paths.workspace_steering` and
`paths.global_steering` still load, with a deprecation warning, as the steering collection's
`workspace_path` and `global_path`.

### Adding or changing a collection

Collections are merged over the packaged defaults, so a project only lists what differs:

```yaml
collections:
  specs:
    enabled: false                # do not sync plans for this project
  settings:
    include: [lsp.json]           # keep mcp.json local
  runbooks:                       # a new collection, central directory runbooks/
    description: Operational runbooks
    workspace_path: docs/runbooks
    include: ["**/*.md"]
    lint: markdown
    git_exclude: false            # the project keeps committing these too
  agents-md:                      # a single file at the repository root
    workspace_path: .
    include: [AGENTS.md]
    max_depth: 1
    lint: markdown
    git_exclude: false
```

Every key is documented in `steersync config default`. A collection needs a `workspace_path`
or a `global_path`; `central_dir` defaults to the collection name; enabled collections may not
share a directory on either side.

## Reaching the central repository

`remote.url` takes two transports. `http://` is refused.

| Transport | URL | How git authenticates |
|---|---|---|
| SSH | `git@gitlab.example.com:acme/kiro-config.git` or `ssh://git@gitlab.example.com/acme/kiro-config.git` | A key loaded into `ssh-agent`, or a key file named in `~/.ssh/config`. |
| HTTPS | `https://gitlab.example.com/acme/kiro-config.git` | A git credential helper by default. With `git.https_token_auth: true`, the token in `$GITLAB_TOKEN`. |

steersync turns off every git prompt, so a missing credential fails at once instead of waiting
for input. The error then says what to do: sign in once through a credential helper, load an
SSH key, or move to HTTPS when port 22 is blocked.

### Token authentication over HTTPS

Off by default. Turn it on when no credential helper is available, for example on a build
agent or a remote workstation:

```yaml
git:
  https_token_auth: true
```

Then export the token in the variable named by `gitlab.token_env` (`GITLAB_TOKEN` by default).
GitLab needs the `write_repository` scope to push over HTTPS; the `api` scope, which merge
requests already need, grants it as well. One token with `api` covers both.

- The token is sent only to the host of `remote.url`, as an HTTP header that git scopes to that
  host (`http.https://<host>/.extraHeader`).
- It reaches git through the environment (`GIT_CONFIG_KEY_<n>` and `GIT_CONFIG_VALUE_<n>`),
  never on the command line, so a process listing does not show it.
- git's own trace redaction is forced on, and steersync masks authorization headers in logs
  and error messages.
- It is never written to a file. Nothing changes in your git configuration.

`steersync doctor` prints one `transport` line: the scheme and host, where the credential
comes from (a helper, the token, or `ssh-agent`), the proxy in effect, and whether
`git ls-remote` reaches the default branch within `git.probe_timeout_seconds` (15 by default).

### Proxies and a company certificate authority

git and the GitLab API honour `HTTPS_PROXY` and `NO_PROXY`. git also reads `http.proxy` from
your git configuration, which wins over the variable.

When a proxy or the server presents a certificate from a company certificate authority:

```bash
# git: trust the company certificate authority for every HTTPS remote.
git config --global http.sslCAInfo /etc/ssl/certs/corp-example-ca.pem

# The GitLab API (merge requests): the same file for Python.
export SSL_CERT_FILE=/etc/ssl/certs/corp-example-ca.pem
```

## The fleet application

```yaml
ui:
  mode: auto            # auto | tui | plain
  theme: textual-dark   # any Textual theme name
```

`ui.mode: auto` opens the full screen application for bare `steersync fleet` on a terminal
and prints the table otherwise; `plain` always prints the table. `tui` still prints the
table when the terminal cannot take the application: standard input or output is not a
terminal, `TERM` is empty or `dumb`, or `CI` or `STEERSYNC_PLAIN` is set. `--plain` does the
same for one run. An unknown `ui.theme` leaves the default theme. See
[steersync fleet](fleet.md#working-across-many-repositories).

## Progress

`push` and `pull` show a progress bar on a terminal, and so does each row of the fleet
application. `--quiet`, `--json` and output that is
not a terminal turn it off. The MCP server sends the same percentages as progress
notifications.

A run is a fixed sequence of phases. A push lints, refreshes the central repository,
commits, transfers and confirms the merge request. A pull refreshes and applies. Each phase
has a weight. The refresh and the transfer report the real percentage that git prints. A
phase that git does not measure moves by time against its expected duration, up to 90
percent of the phase, then waits for the phase to end. The bar never goes backwards and
reaches 100 percent only when the run ends.

```yaml
ui:
  progress:
    learn: true       # learn phase durations per remote host
    weights:
      push: {lint: 5, refresh: 15, commit: 5, transfer: 55, merge-request: 20}
      pull: {refresh: 60, apply: 40}
    expected_seconds: {lint: 1, refresh: 3, commit: 1, transfer: 5, merge-request: 2, apply: 1}
```

With `learn: true` each finished phase updates a moving average for the central host in
`$XDG_STATE_HOME/steersync/timings.json`, and that average replaces `expected_seconds` for
the host. Weights and expected durations must be positive.

## Reliability

| Mechanism | Configuration |
|---|---|
| Clone, fetch, ls-remote and push retry transient network and server errors with exponential backoff and jitter. Authentication and not found errors fail at once. | `git.retries`, `git.retry_backoff_seconds`, `git.retry_max_backoff_seconds` |
| An exclusive lock serialises processes sharing a cache clone, such as a Kiro session hook and a git hook. The operating system releases it if a process dies. | `sync.lock_timeout_seconds` |
| A corrupt or half written cache clone, or a stale `index.lock`, is deleted and cloned again. The cache is never deleted for network errors. | automatic |
| A failed push always resets the cache clone to a clean default branch. | automatic |
| From a pre-push hook each git call is capped and retried at most once, and no failure, including an unexpected bug, blocks the push unless strict mode is on. | `hook.timeout_seconds`, `hook.strict` |
| Central and local content larger than the limits is refused. | `sync.max_files`, `sync.max_total_bytes` |
| When the central repository cannot be reached and a cache clone exists, `pull` and `status` apply the cached copy of the default branch and say so (`offline` in JSON output). Permanent errors such as authentication failures still fail, and `push` never uses the cache. | `sync.offline_fallback` |
| `pull --best-effort` (the Kiro session hook) runs with the hook time budget, so a slow server never stalls a session start. | `hook.timeout_seconds` |
| `pull --best-effort` prints at most this many characters and says when it cut its output, because Kiro CLI 3.6 passes only the start of longer hook output to the agent. | `hook.max_output_chars` |
| GitLab API calls retry 429, 502, 503, 504 and a transient 404 with backoff, honouring `Retry-After`, and print each retry. Creating a merge request is idempotent: a retry first looks for the one an earlier attempt may have opened. | `gitlab.retries`, `gitlab.retry_statuses`, `gitlab.retry_backoff_seconds`, `gitlab.retry_max_backoff_seconds`, `gitlab.retry_not_found` |
| A damaged sync record or fleet registry is renamed aside (`*.corrupt-<time>`) and treated as absent, so the next pull keeps every local file and reports it, instead of failing or overwriting. | automatic |
| A forced overwrite takes a verified backup first and aborts if anything changed meanwhile. | `fleet.backup_keep_days`, `fleet.backup_max_bytes` |

## How pull decides what to write

steersync records the hash of every file it wrote, per collection, in a sync record
(`<git dir>/steersync/lock.json` for a workspace, so it never shows up in `git status`, and
`~/.kiro/steersync.lock.json` globally). Text files are compared with line endings
normalised, so a CRLF checkout is not a local edit.
Version 1 lock files written by steersync 0.1 are read as the steering collection. On the
next pull:

| Local file | Compared with | Result |
|---|---|---|
| Missing | | Added |
| Equals central | | Unchanged |
| Equals lock, differs from central | | Updated |
| Differs from lock and central | | Kept and reported as a conflict (`--force` overwrites) |
| In lock, removed centrally, unmodified | | Deleted (`sync.prune: false` keeps it) |
| Never synced | | Left alone and reported as local only |

Kiro metadata is never written into steering front matter; all tool state lives in the lock
file, so documents stay exactly as authored. Pulling a subset of collections leaves the lock
entries of the others untouched.

## Less common settings

Every key, with its default, is in
[`steersync.example.yaml`](https://github.com/SCGIS-Wales/steersync/blob/main/steersync.example.yaml)
and `steersync config default`. These are rarely changed:

| Key | Default | What it does |
|---|---|---|
| `remote.global_dir`, `remote.projects_dir` | `global`, `projects` | Top level directories of the central repository for `~/.kiro` content and per project content. |
| `remote.allow_local` | `false` | Accept a local path or `file://` URL as the central repository (tests and demos). |
| `git.clone_depth` | `1` | Depth of the cache clone of the central repository. |
| `paths.global_lock` | `steersync.lock.json` | Name of the sync record kept in the Kiro home for `~/.kiro` content. |
| `sync.strict_pull` | `false` | Refuse to pull central content that has lint errors, as `steersync pull --strict` does. |
| `gitlab.auto_merge_request` | `true` | Ask GitLab to open a merge request with push options on every push. |
| `gitlab.remove_source_branch`, `gitlab.squash` | `true`, `false` | Merge request options sent with the push. |
| `lint.require_h1` | `true` | Steering files need a level one heading. |
| `lint.mcp_registry_mode` | `false` | Report `mcp.json` servers not declared `{"type": "registry"}` (rule `mcp-registry-mode`, info), for machines governed by a Kiro MCP registry. |
| `lint.file_reference_check` | `true` | Check that `#[[file:...]]` references point at existing files. |
| `lint.pymarkdown.disabled_rules` | `[]` | PyMarkdown rule ids to leave out, such as `MD013`. |
| `lint.practice_limits.*` | | Thresholds of the best practice warnings: size of always included steering (`always_file_bytes` 16384, `always_total_bytes` 49152), `auto_description_min_chars` 20, skill name and description lengths (64, 1024), `skill_body_max_lines` 500, `hook_timeout_max_seconds` 300, `prompt_name_max_chars` 50. |
| `lint.kiro_limits.*` | | Limits Kiro itself enforces: `agent_file_resources_max` 32, `agent_file_resources_chars` 100000, `file_bytes_skip` 1048576 (Kiro skips larger files). |
| `lint.frontmatter.metadata_key`, `lint.frontmatter.knowledge_keys` | `metadata`, `title domain verified_on sources relations` | Where organisational front matter goes, and the knowledge keys allowed in steering. |
| `lint.budgets.chars_per_token`, `lint.budgets.dup_rule_min_chars` | `4`, `24` | Token estimate for context budgets, and the shortest rule checked for duplicates. |
| `lint.fix.max_passes` | `100` | How often `lint --fix` reruns the fixers before it gives up. |
| `lint.upgraded_agent_keys` | `allowedTools toolsSettings kiroUpgrade` | Keys an agent upgraded by Kiro may still carry. |
| `lint.review_rule_keys.*` | | Keys allowed in `REVIEW_RULES.yaml` per section. |
| `ux.confirm_after_select`, `ux.remember_selection`, `ux.show_undo_hint` | `false`, `true`, `true` | Ask again after the checkbox, preselect your last selection, print the undo command after a run. |
