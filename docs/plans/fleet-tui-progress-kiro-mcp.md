# Interactive Fleet UI, Honest Progress, Quiet Output, Kiro 3.8 and MCP Resilience Implementation Plan

> **For agentic workers:** Required sub skill: use `superpowers:subagent-driven-development`
> (recommended) or `superpowers:executing-plans` to implement this plan task by task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn `steersync fleet` into a full screen interactive application with real progress
bars and no needless questions, make `status` and warnings say only what matters, bring the
rules up to Kiro CLI 3.8.1, and make the MCP server dependable under failure.

**Architecture:** A pure view model (`fleet_view.py`) feeds one thin Textual application
(`fleet_app.py`); the same cells render the plain table, so scripts and terminals without a
TTY keep working. Progress is one typed event (`progress.Tick`) emitted by `sync.push` and
`sync.pull`, fed by real `git --progress` percentages and weighted by phase, and consumed by
the application, the plain command line bar and the MCP progress notifications alike.

**Tech Stack:** Python 3.14, click 8, Textual 8.2 (new), rich 14.2 or later, questionary
(setup and init only), pydantic 2, MCP Python SDK 2.3, pytest 9, hypothesis, mypy strict, ruff.

**Spec:** Sections 1 to 3 of this document are the spec. Read the whole document first.

Audience: Claude Code, working in this repository.
Baseline: `main` at `e5213eb` (Release 0.11.0). Target release: 0.12.0.
Author: Dejan Gregor.

## Global Constraints

- Python 3.14 or newer. Functional style: modules of pure functions; pydantic models and
  NamedTuples only as typed records. One exception: Textual requires subclasses of `App`,
  `Screen` and `ModalScreen`. They live in `fleet_app.py` only and hold no logic: every
  decision is a function in `fleet_view.py` or `progress.py`.
- Every option is configuration (`resources/default_config.yaml` plus the pydantic model in
  `config.py`). No host names, weights, limits or key lists in code.
- Every git call goes through `steersync.gitops.run_git`. Never a shell.
- Secrets never appear in argv, logs, tool results or the screen.
- Dependencies: add `textual>=8.2,<9`; raise rich to `rich>=14.2,<16` (Textual 8.2.8 requires
  rich 14.2.0 or later). Keep `questionary` for `setup` and `init`. No other new runtime
  dependency. Run `uv lock` in the same commit.
- Tests use real local git repositories (see `tests/conftest.py`), not mocks. Async scenarios
  run inside ordinary test functions with `asyncio.run(...)`, as `tests/test_mcp_server.py`
  does. No new pytest plugin. Coverage stays at 90 percent or more. `filterwarnings = error`
  stays.
- Test sketches in this plan fix the names and the assertions. Fixtures are named by role:
  `in_project` is a project repository set up against the local central repository (defined
  in `tests/test_cli.py` and `tests/test_mcp_server.py`), `fleet_env`, `central`, `env` and
  `config_file` come from `tests/conftest.py`. Where a target test file lacks a fixture, build
  the repository with `make_project` as its neighbouring tests do. Where a sketch calls an
  existing function, match its real signature.
- Checks before every commit: `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run mypy`, `uv run pytest --cov`, `uv run bandit -c pyproject.toml -r src -ll`.
- One pull request per phase (section 4), Conventional Commits title, notes under
  `## [Unreleased]` in `CHANGELOG.md`, merged when green. Releases are automatic.
- Nobody uses steersync yet. Breaking changes are fine. No shims, no deprecation paths:
  remove what is replaced, with its tests.
- A command never asks more than one question. Selecting rows and pressing a key is the
  approval. A typed confirmation remains only for a destructive step with no backup.
- Colour never carries meaning alone: every state is a glyph plus a word. `NO_COLOR` is
  honoured.
- No new file inside any repository steersync works in.
- Prose in documentation and messages: Oxford English, short sentences, no hyphenated
  compounds and no dashes outside code.

## Review Focus

Conditions the spec implies that are most likely to bite a user. Each has a test in the task
named.

1. Terminal narrower than 80 columns, or resized during a run: the application keeps working,
   the detail pane hides, nothing crashes (Task 6).
2. No TTY, `TERM=dumb`, `CI` set or `--plain`: bare `steersync fleet` prints the plain table and
   never starts Textual (Task 6).
3. git prints no progress lines (tiny transfer, old git): the bar still advances by phase and
   ends at 100 percent (Tasks 5 and 7).
4. The central repository fails or rejects credentials during a batch: that row fails with one
   line, the others continue, the exit code is 5 (Task 7).
5. Ctrl C or `q` during a run: the running git process group ends, the rest are marked
   skipped, the terminal is restored, a summary is printed (Task 7).

---

## 1. What the user reported

Verbatim requirements from screenshots of `steersync fleet` and `steersync status` on an
Ubuntu workstation:

1. The interface is clunky and primitive: a menu, then a list, then the table printed again.
   It must be one interactive screen, not pages.
2. Too many yes or no confirmations when pushing and pulling.
3. Push and pull need a good estimate of progress as a percentage bar.
4. Warnings are too verbose (eight proposal branch names printed in full).
5. `~/.kiro` must not be pushed by default.
6. `steersync status` prints dozens of `(local only)` lines and no useful summary.
7. Is an HTTPS GitLab remote supported, or only git over SSH?
8. Check what recent Kiro configuration is missing or needs adjusting.
9. The MCP server must work reliably and resiliently.

## 2. Findings (verified on `main` at `e5213eb` and on the web, 6 December 2026)

| # | Finding | Evidence | Consequence |
|---|---|---|---|
| F1 | The workstation runs 0.9.0 or older. | The prompts in the screenshots, `Select repositories (space to toggle, enter to confirm)` and `Proceed? (y/N)`, exist only up to tag `v0.9.0`. PyPI serves 0.11.0. | Requirement 2 is largely met by 0.10.0 (one plan, one checkbox) and requirement 5 by 0.11.0 (`fleet.include_global: false`). Upgrade first (section 3). Task 16 makes a stale install visible. |
| F2 | The interactive overview is a questionary loop that prints the table again after every action. | `cli_fleet_actions.overview`. | Replace it with a full screen application (Tasks 6 to 8). |
| F3 | Progress is three or four coarse steps and only the MCP server receives them. git runs with `--quiet` and output is read at exit. | `sync.Progress`, `sync.push` steps 0 to 4, `gitops._execute` uses `communicate`. | A typed progress event and streamed `git --progress` (Tasks 3 to 5). |
| F4 | The proposal warning is printed twice, once by the logger with every branch name and once by the CLI. | `sync._other_proposals` logs at WARNING; `cli._echo_existing` prints the list. | One line, details on request (Task 1). The cause is that every push with new content leaves the previous proposal branch behind (Task 9). |
| F5 | `status` lists every file, including every local only file, for the global scope too. | `cli.status`, `cli_common._plan_lines`. | A summary table with a next step; files only with `-v`; global scope only with `--global` (Task 2). |
| F6 | HTTPS is supported. `remote.url` accepts `https://`, `ssh://` and `git@host:path`; `http://` is refused. Authentication is left to git; prompts are disabled, so an HTTPS remote with no credential helper fails instead of asking. The GitLab API always uses HTTPS with `$GITLAB_TOKEN`. | `config.validate_remote_url`, `gitops.git_environment` (`GIT_TERMINAL_PROMPT=0`, `core.askPass=`), `gitlab.resolve_client`. | Explain the failure and offer token authentication as an opt in (Task 10). |
| F7 | `SubagentStop` (Kiro CLI 3.6.0) is missing from the hook triggers. | `kiro_rules.HOOK_TRIGGERS`, `schema/hook.py`; Kiro CLI changelog 3.6.0 and https://kiro.dev/docs/hooks/types/. | Task 11. |
| F8 | Kiro reviewer (Preview, CLI 3.8.1) reads `REVIEW.md` and `REVIEW_RULES.yaml` from the repository root. steersync has no collection for them. | https://kiro.dev/changelog/cli/ (3.8.1). | An opt in `review` collection (Task 12). |
| F9 | Agent top level keys, hook triggers other than F7, workflows, sandbox and `mcp.json` handling match the current Kiro references. `requestTimeout` and `oauthScopes` on an MCP server are not checked. | https://kiro.dev/docs/custom-agents/configuration-reference/, `lint.agent_fields`, `kiro_rules.mcp_issues`. | Small additions in Task 13. |
| F10 | The MCP server turns only `SteersyncError` and `OSError` into tool errors; a tool can outlive Kiro's request timeout (git 120 s, two retries, then the GitLab API, against `requestTimeout` 180000 ms); two writing tools can run at once for one repository; a cancelled call leaves git running. | `mcp_server._run`, `hooks.py` MCP entry, `config.GitConfig`. | Tasks 14 to 16. |

Kiro CLI changes from 3.2.0 to 3.8.1 and what steersync does about each:

| Kiro CLI | Change | steersync |
|---|---|---|
| 3.2.0 | MCP sign in works without an `oauth` block. | No change: `oauth` is already optional. |
| 3.3.0 | `compaction.autoCompactionThreshold`, also in a workspace `cli.json`. | Golden case that the key passes in the `cli-settings` collection (Task 13). |
| 3.4.0 | `PermissionRequest` hook; `PreToolUse` may return `updatedInput`. | Trigger already known. Minimum version table (Task 11). |
| 3.5.0 | `auth.portalUrl`, `kiro-cli mcp idp setup`. | Check whether `auth.portalUrl` is global only (Task 13). |
| 3.6.0 | `SubagentStop` hook; hook output over 3,000 characters is saved to a file. | Add the trigger (Task 11); bound the session hook output (Task 13). |
| 3.7.0 | `UserPromptSubmit` can block; MCP servers can serve skills. | Nothing to lint. Serving central skills over MCP is left out (section 5). |
| 3.8.0 | Memories sync across devices. | Never synced by steersync; unchanged. |
| 3.8.1 | Kiro reviewer (Preview): `REVIEW.md`, `REVIEW_RULES.yaml`. | `review` collection (Task 12). |

## 3. Before any code: upgrade the workstation

```bash
# 1. Show the installed version. The screenshots match 0.9.0 or older.
#    Next: step 2.
steersync --version

# 2. Upgrade the uv tool install to the newest release (0.11.0 today).
#    If it was installed another way, use that installer's upgrade command instead.
#    Next: step 3.
uv tool upgrade steersync

# 3. Move the version pins in the Kiro session hook and the MCP entry to the new version.
#    Next: step 4.
steersync setup --yes

# 4. Open the fleet again. ~/.kiro is no longer listed and push asks once, not twice.
steersync fleet
```

## 4. Phases

| Phase | Pull request title | Tasks |
|---|---|---|
| 1 | `feat!: status is a summary; warnings are one line` | 1, 2 |
| 2 | `feat: progress events with real git percentages` | 3, 4, 5 |
| 3 | `feat!: steersync fleet is a full screen application` | 6, 7, 8 |
| 4 | `feat: a new proposal replaces your earlier ones` | 9 |
| 5 | `feat: HTTPS remotes explain themselves; optional token authentication` | 10 |
| 6 | `feat: Kiro CLI 3.8.1 (SubagentStop, reviewer files, verified version)` | 11, 12, 13 |
| 7 | `fix: MCP server error boundary, time budget, serial writes, clean shutdown` | 14, 15, 16 |

Phases 1, 4, 5, 6 and 7 are independent of each other. Phase 3 needs phase 2. Phase 3 reads
`RepoStatus.proposals` from Task 2.

## 5. Considered and left out

- Replacing questionary in `setup` and `init`: they are linear and already ask once.
- Parallel pushes to one central remote: serial pushes keep merge request creation ordered.
- Serving central skills through the MCP Skills extension (Kiro CLI 3.7.0): a second
  distribution path for the same files.
- Syncing `~/.kiro/settings/sandbox.json`: global configuration is out of scope by default.
- A snapshot test plugin for Textual: the pilot assertions in Tasks 6 and 7 are enough and
  add no plugin risk under pytest 9 with `filterwarnings = error`.
- A web interface.

## 6. Target design of the fleet application

At 120 columns or more:

```text
 steersync fleet 0.12.0   central gitlab.example.com:team/kiro-project-configs @ d52d9192   refreshed 10s ago
 3 repositories · 1 needs attention · 1 selected
┌────────────────────────────────────────────────────────────────────────┬──────────────────────────────────┐
│     Repository               State           Push        Pull  Proposal│ ~/code/app-registration          │
│  ●  ~/code/app-registration  ↑ local-ahead   +31 ~0 -0     ·   8 open  │ platform/app-registration        │
│     ~/code/infra-api         ✓ in-sync           ·         ·           │ 31 files to push, none to pull   │
│     ~/code/user-api          ✓ in-sync           ·         ·           │                                  │
│                                                                        │ steering                         │
│                                                                        │   push add  api-design.md        │
│                                                                        │   push add  python-cli.md        │
│                                                                        │ 8 open proposals (m opens)       │
└────────────────────────────────────────────────────────────────────────┴──────────────────────────────────┘
 Pushing 1 of 1  ━━━━━━━━━━━━━━━━━━━━━╸━━━━━━━━━━━━  62%  0:07 left   app-registration: writing objects
 space select  a all  p push  l pull  o overwrite  enter details  / filter  g global  r refresh  ? help  q quit
```

Rules:

- One screen. The table, the detail pane, the progress line and the key bar are always in
  place; nothing scrolls away and nothing is printed above or below while the application runs.
- The detail pane follows the cursor. It replaces "Show details for one repository".
- Keys: `space` toggles the cursor row; `a` selects every row in state `local-ahead`,
  `central-ahead` or `diverged`, and clears the selection when pressed again; `p` push; `l`
  pull, local edits kept; `o` overwrite local edits from central; `enter` or `d` shows or
  hides the detail pane; `/` filters by path or project; `g` shows or hides the `~/.kiro` row
  for this session; `r` refreshes; `m` opens the merge request of the cursor row in the
  browser; `y` copies the rerun command of a failed row; `L` shows the log pane; `?` help;
  `q` or Ctrl C quits.
- `p` and `l` act on the selected rows that are eligible, or on the cursor row when nothing
  is selected. They start at once. No confirmation. Rows that cannot take part are named in
  one toast with the reason.
- `o` is the only question in the application: one modal that lists the files, says a backup
  is taken first and how to undo it, with `Cancel` as the default button.
- The `~/.kiro` row is hidden unless `g`, `--global` or `fleet.include_global: true`. Even when
  shown, `a` never selects it.
- While a batch runs, each row shows its own bar in the State column and the bottom line
  shows the total. `p`, `l`, `o` and `r` are disabled. The first `q` stops after ending the
  current git call and marks the rest skipped; a second `q` quits.
- After a batch: a toast (`Pushed 4 · failed 1`), failed rows keep `✗ failed` with the reason
  in the detail pane, the table refreshes in place. On exit the short summary of everything
  done in the session is printed to the terminal, so the scrollback keeps the merge request
  links. Exit code 5 when anything failed.
- Width: detail pane beside the table at 120 columns or more, below it from 80 to 119, hidden
  under 80 (then `enter` opens it full screen).
- Log records go to the log pane, not the terminal, while the application runs.
- No repositories: a centred hint, `No repositories yet. Run: steersync fleet scan ~/code`.

Progress model:

- A run is a fixed sequence of phases with weights from `ui.progress.weights`. Push: `lint` 5,
  `refresh` 15, `commit` 5, `transfer` 55, `merge-request` 20. Pull: `refresh` 60, `apply` 40.
- `refresh` and `transfer` report the real fraction parsed from `git --progress`.
- A phase with no measure moves by elapsed time against its expected duration, up to 90
  percent of the phase, then waits for the phase to end. Expected durations start from
  `ui.progress.expected_seconds` and, with `ui.progress.learn: true`, become a moving average
  per remote host stored in `$XDG_STATE_HOME/steersync/timings.json`.
- The displayed value never goes backwards and reaches 100 percent only when the run ends.
- The time left comes from the bar widget (rich `TimeRemainingColumn`, Textual
  `ProgressBar(show_eta=True)`).

---

## Phase 1: quiet output

### Task 1: The proposal warning is one line

**Files:**
- Modify: `src/steersync/sync.py` (`_other_proposals`)
- Modify: `src/steersync/cli.py` (`_echo_existing`)
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces: `cli._echo_existing(branches: tuple[str, ...], project: str | None) -> None`
  prints exactly one line to stderr:
  `note: {n} other open proposal(s) for {project} (steersync status -v lists them)`, with
  `proposal` or `proposals` by count. `sync._other_proposals` logs the names at DEBUG and
  nothing at WARNING.

- [ ] **Step 1: Write the failing test**

```python
def test_other_proposals_are_one_line(runner: CliRunner, in_project: Path) -> None:
    steering = in_project / ".kiro" / "steering"
    for n in range(3):  # three pushes with different content leave two earlier proposals
        (steering / "note.md").write_text(f"# Note\n\nEdit {n}.\n")
        result = runner.invoke(main, ["push"])
        assert result.exit_code == 0, result.output
    lines = [line for line in result.stderr.splitlines() if "proposal" in line]
    assert len(lines) == 1
    assert lines[0].startswith("note: 2 other open proposals for ")
    assert lines[0].endswith("(steersync status -v lists them)")
    assert "kiro-config/" not in result.stderr
```

- [ ] **Step 2: Run it and see it fail**

Run: `uv run pytest tests/test_cli.py::test_other_proposals_are_one_line -v`
Expected: FAIL (two lines, branch names present).

- [ ] **Step 3: Change `_other_proposals` to `log.debug` and `_echo_existing` to the one line above**

- [ ] **Step 4: Run the test, then the whole file**

Run: `uv run pytest tests/test_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** `fix: the proposal warning is one line`

### Task 2: `steersync status` is a summary

**Files:**
- Create: `src/steersync/status_view.py`
- Modify: `src/steersync/fleet.py` (`RepoStatus`, `_repo_status`)
- Modify: `src/steersync/cli.py` (`status`)
- Modify: `docs/commands.md`, `docs/getting-started.md`
- Test: `tests/test_status_view.py`, `tests/test_cli.py`

**Interfaces:**
- Produces: `RepoStatus.proposals: tuple[str, ...] = ()`, every proposal branch for the
  project found in `CentralSnapshot.branches` with `config.branch.project_glob(project)`
  (no extra network call). `document()` gains `"proposals"`.
- Produces in `status_view.py`:
  - `class CollectionRow(NamedTuple): collection: str; push: Counts; pull: Counts; both: int`
  - `collection_rows(row: RepoStatus) -> list[CollectionRow]`, grouped from `row.files`,
    collections with nothing omitted, sorted by name.
  - `next_step(row: RepoStatus, lint_errors: int) -> str`: `steersync lint --fix` when
    `lint_errors`; else by state: `local-ahead` gives `steersync push`, `central-ahead`
    `steersync pull`, `diverged` `steersync pull, then compare the files marked both`,
    `proposed` `get the merge request reviewed`, `in-sync` `nothing to do`.
  - `render_status(row: RepoStatus, remote: RemoteStatus, lint: LintReport | None, console: Console, *, verbose: bool) -> None`
- Text output of `steersync status` is built from `fleet.collect([root], env, include_global=...)`
  and `cli._workspace_report`. `status --json` keeps using `sync.status` unchanged.
- New options on `status`: `-v/--verbose` (file lists and proposal names) and the existing
  `global_option` from `cli_fleet` (`--global/--no-global`, default `fleet.include_global`).
- Outside a repository and without `--global`, the whole output is:
  `not inside a repository with an origin remote; steersync fleet shows every repository,
  steersync status --global shows ~/.kiro` (exit 0).

Default output shape (at most one line per collection that differs):

```text
central  gitlab.example.com:team/kiro-project-configs @ d52d9192 (refreshed 10s ago)
project  platform/app-registration   ↑ local-ahead

 Collection   To push      To pull   Both changed
 steering     +31 ~0 -0       ·           ·

 8 open proposals · lint: 0 errors, 2 warnings
 Next: steersync push
```

- [ ] **Step 1: Write the failing tests**

```python
def test_status_is_a_summary(fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(fleet_env["ahead"])
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0, result.output
    assert "+1 ~0 -0" in result.output
    assert "new.md" not in result.output
    assert "local only" not in result.output
    assert result.output.rstrip().endswith("Next: steersync push")
    assert len(result.output.splitlines()) <= 12


def test_status_verbose_lists_files(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fleet_env["ahead"])
    assert "new.md" in CliRunner().invoke(main, ["status", "-v"]).output


def test_status_outside_a_repository_points_to_fleet(
    fleet_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0
    assert "steersync fleet" in result.output
    assert len(result.output.splitlines()) == 1


@pytest.mark.parametrize(
    ("state", "errors", "expected"),
    [
        ("local-ahead", 0, "steersync push"),
        ("central-ahead", 0, "steersync pull"),
        ("in-sync", 0, "nothing to do"),
        ("local-ahead", 2, "steersync lint --fix"),
    ],
)
def test_next_step(state: str, errors: int, expected: str) -> None:
    row = RepoStatus(path="/r", project="p", remote="u", state=state)
    assert next_step(row, errors) == expected
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_status_view.py tests/test_cli.py -k status -v`
Expected: FAIL (`status_view` missing; file names in the output).

- [ ] **Step 3: Implement `RepoStatus.proposals`, `status_view.py` and the new `status` text path**

`render_status` uses a rich `Table(box=box.SIMPLE_HEAD)`; counts through `Counts.render()`
with `·` for none. Remove the text branch of the old `status` and `_plan_lines` use there;
`_plan_lines` stays for `push` and `pull`.

- [ ] **Step 4: Run the tests and the suite**

Run: `uv run pytest -k "status or fleet" -v`
Expected: PASS. Update `test_pull_push_status_round_trip` to the new text.

- [ ] **Step 5: Commit** `feat!: status is a summary with a next step`

---

## Phase 2: progress

### Task 3: The progress model

**Files:**
- Create: `src/steersync/progress.py`
- Modify: `src/steersync/config.py` (new `UiProgressConfig`, `UiConfig`; `Config.ui`)
- Modify: `src/steersync/resources/default_config.yaml`, `steersync.example.yaml`, `docs/configuration.md`
- Modify: `src/steersync/paths.py` (`timings_path`)
- Test: `tests/test_progress.py`, `tests/test_config.py`

**Interfaces:**
- Produces in `progress.py`:

```python
Phase = Literal["lint", "refresh", "commit", "transfer", "merge-request", "apply"]

class Tick(NamedTuple):
    phase: Phase
    fraction: float | None  # 0..1 inside the phase; None: no measure
    message: str

OnTick = Callable[[Tick], None]

class Meter(NamedTuple):
    phase: Phase
    fraction: float | None
    phase_started: float
    shown: float  # 0..1 of the whole run, never decreases
    message: str

def parse_git_progress(text: str) -> tuple[str, float] | None
def transfer_fraction(stage: str, fraction: float, direction: Literal["send", "receive"]) -> float | None
def overall(phase: Phase, fraction: float, weights: Mapping[str, float]) -> float
def estimate(elapsed: float, expected: float) -> float            # min(0.9, elapsed / expected)
def advance(meter: Meter | None, tick: Tick, now: float) -> Meter
def read(meter: Meter, now: float, weights: Mapping[str, float], expected: Mapping[str, float]) -> Meter
def load_timings(path: Path) -> dict[str, float]
def record_timing(path: Path, key: str, seconds: float, *, alpha: float = 0.3) -> None
```

- `weights` is the ordered mapping for one action; its key order is the phase order.
  `overall` is the sum of the weights before `phase` plus `fraction` of its own weight,
  divided by the total.
- `transfer_fraction` folds git stages into one value. Send: `Counting objects` 0 to 0.05,
  `Compressing objects` 0.05 to 0.20, `Writing objects` 0.20 to 1. Receive:
  `Counting objects` and `Compressing objects` 0 to 0.20, `Receiving objects` 0.20 to 0.90,
  `Resolving deltas` 0.90 to 1. Unknown stage: `None`.
- `read` returns the meter with `shown = max(shown, overall(...))`, using `fraction` when
  measured and `estimate(now - phase_started, expected[phase])` otherwise.
- `record_timing` keeps `alpha * seconds + (1 - alpha) * old` under `key`
  (`"{host}:{phase}"`), written atomically like `registry._save`.
- `paths.timings_path(env) -> Path` is `state_root(env) / "timings.json"`.
- Configuration (model `UiConfig`):

```yaml
ui:
  mode: auto            # auto | tui | plain
  theme: textual-dark   # any Textual theme name
  progress:
    learn: true
    weights:
      push: {lint: 5, refresh: 15, commit: 5, transfer: 55, merge-request: 20}
      pull: {refresh: 60, apply: 40}
    expected_seconds: {lint: 1, refresh: 3, commit: 1, transfer: 5, merge-request: 2, apply: 1}
```

- [ ] **Step 1: Write the failing tests**

```python
def test_parse_git_progress() -> None:
    assert parse_git_progress("Writing objects:  45% (9/20), 1.2 MiB | 800 KiB/s") == (
        "Writing objects",
        0.45,
    )
    assert parse_git_progress("remote: Compressing objects: 100% (3/3), done.") == (
        "Compressing objects",
        1.0,
    )
    assert parse_git_progress("To gitlab.example.com:team/repo.git") is None


PUSH = {"lint": 5, "refresh": 15, "commit": 5, "transfer": 55, "merge-request": 20}


def test_overall_is_weighted() -> None:
    assert overall("lint", 0.0, PUSH) == 0.0
    assert overall("transfer", 0.5, PUSH) == pytest.approx(0.525)
    assert overall("merge-request", 1.0, PUSH) == 1.0


def test_estimate_waits_at_ninety_percent() -> None:
    assert estimate(1.0, 2.0) == 0.5
    assert estimate(100.0, 2.0) == 0.9


def test_meter_never_goes_backwards() -> None:
    expected = {phase: 1.0 for phase in PUSH}
    meter = read(advance(None, Tick("transfer", 0.8, "writing"), 0.0), 0.0, PUSH, expected)
    later = read(advance(meter, Tick("transfer", 0.1, "retry"), 1.0), 1.0, PUSH, expected)
    assert later.shown == meter.shown


@given(st.lists(st.floats(0, 1), min_size=1, max_size=20))
def test_shown_is_monotonic(fractions: list[float]) -> None:
    expected = {phase: 1.0 for phase in PUSH}
    meter, last = None, 0.0
    for index, fraction in enumerate(fractions):
        meter = read(
            advance(meter, Tick("transfer", fraction, ""), float(index)),
            float(index),
            PUSH,
            expected,
        )
        assert meter.shown >= last
        last = meter.shown


def test_timings_are_a_moving_average(tmp_path: Path) -> None:
    path = tmp_path / "timings.json"
    record_timing(path, "host:transfer", 10.0)
    record_timing(path, "host:transfer", 20.0)
    assert load_timings(path)["host:transfer"] == pytest.approx(13.0)
```

- [ ] **Step 2: Run and see them fail**

Run: `uv run pytest tests/test_progress.py -v`
Expected: FAIL (`steersync.progress` missing).

- [ ] **Step 3: Implement `progress.py`, `UiConfig`, the defaults and `timings_path`**

Validation in `UiConfig`: weights positive; every phase in `expected_seconds` positive.

- [ ] **Step 4: Run the tests** (`uv run pytest tests/test_progress.py tests/test_config.py -v`): PASS.

- [ ] **Step 5: Commit** `feat: progress model with weighted phases and learned timings`

### Task 4: git reports progress while it runs

**Files:**
- Modify: `src/steersync/gitops.py` (`_execute`, `run_git`, `push_branch`, `ensure_cache_clone`, `_refresh_clone`)
- Test: `tests/test_gitops.py`

**Interfaces:**
- Consumes: `progress.parse_git_progress`.
- Produces: `GitProgress = Callable[[str, float], None]`;
  `run_git(..., on_progress: GitProgress | None = None)`. When given, stderr is read while
  the process runs (a reader thread; lines end at `\r` or `\n`), each parsed line calls
  `on_progress(stage, fraction)`, and the complete stderr is still returned in `GitResult`.
  Timeout, process group kill, retries and error text are unchanged.
- `push_branch(..., on_progress=None)`, `ensure_cache_clone(..., on_progress=None)` and
  `_refresh_clone(..., on_progress=None)` pass it through and, when it is set, replace
  `--quiet` with `--progress` on `push`, `fetch` and `clone`.
- Produces: `split_progress(buffer: str) -> tuple[list[str], str]`, complete lines and the
  unfinished rest.

- [ ] **Step 1: Write the failing tests**

```python
def test_split_progress_handles_carriage_returns() -> None:
    lines, rest = split_progress("Writing objects:  10% (1/10)\rWriting objects:  20% (2/10)\rWri")
    assert lines == ["Writing objects:  10% (1/10)", "Writing objects:  20% (2/10)"]
    assert rest == "Wri"


def test_push_reports_progress(central: Path, tmp_path: Path, env: dict[str, str]) -> None:
    # a clone of the central repository with one new commit on branch "p" (as the other tests here build it)
    seen: list[tuple[str, float]] = []
    gitops.push_branch(
        Config(),
        clone,
        url=str(central),
        branch="p",
        push_options=[],
        env=gitops.git_environment(env),
        on_progress=lambda s, f: seen.append((s, f)),
    )
    assert ("Writing objects", 1.0) in seen


def test_failure_text_survives_streaming(tmp_path: Path, env: dict[str, str]) -> None:
    with pytest.raises(GitError, match="ls-remote failed"):
        gitops.run_git(
            Config(),
            ["ls-remote", str(tmp_path / "missing")],
            env=gitops.git_environment(env),
            on_progress=lambda s, f: None,
        )
```

- [ ] **Step 2: Run and see them fail** (`uv run pytest tests/test_gitops.py -k "progress or streaming" -v`).

- [ ] **Step 3: Implement the streaming read in `_execute` behind `on_progress`**

Without `on_progress` the code path stays `communicate`, so every existing caller behaves as
before. With it: one thread drains stderr in chunks through `split_progress`, stdout is read
by `communicate` as today, and the timeout still ends the whole process group.

- [ ] **Step 4: Run `uv run pytest tests/test_gitops.py tests/test_hardening.py -v`**: PASS, including the timeout tests.

- [ ] **Step 5: Commit** `feat: git push, fetch and clone report progress while they run`

### Task 5: sync emits ticks; the command line shows a bar; MCP reports percentages

**Files:**
- Create: `src/steersync/progress_ui.py`
- Modify: `src/steersync/sync.py` (`pull`, `_push_unlocked`, `push`, `refresh_central`; remove `Progress`, `_no_progress`)
- Modify: `src/steersync/fleet.py` (`push_one`, `pull_one`)
- Modify: `src/steersync/cli.py` (`pull`, `push`), `src/steersync/fleet_plan.py`, `src/steersync/cli_fleet_actions.py`
- Modify: `src/steersync/mcp_tools.py`, `src/steersync/mcp_server.py` (`_progress_bridge`)
- Test: `tests/test_sync.py`, `tests/test_progress_ui.py`, `tests/test_mcp_server.py`

**Interfaces:**
- Consumes: Task 3 (`Tick`, `OnTick`, `Meter`, `advance`, `read`, `record_timing`), Task 4.
- Produces: `sync.push(..., on_tick: OnTick | None = None)` and
  `sync.pull(..., on_tick: OnTick | None = None)` replace the `progress` parameter. Push emits,
  in order: `lint` (None, then 1.0), `refresh` (git fractions through `transfer_fraction(...,
  "receive")`), `commit`, `transfer` (git fractions, `"send"`), `merge-request`, and last
  `Tick("merge-request", 1.0, "pushed {branch}")`. Pull emits `refresh`, then `apply` with
  `index / total`, and last `Tick("apply", 1.0, ...)`. A run with nothing to do still ends with
  the final tick.
- Produces: `fleet.push_one(row, env, *, dry_run=False, on_tick=None)`,
  `fleet.pull_one(row, env, *, overwrite=False, dry_run=False, on_tick=None)`.
- Produces in `progress_ui.py`:
  `bar(console: Console, label: str, weights: Mapping[str, float], expected: Mapping[str, float], *, clock=time.monotonic) -> AbstractContextManager[OnTick]`.
  A rich `Progress` on the given console (description, `BarColumn`, percentage,
  `TimeRemainingColumn`), updated five times a second through `progress.read`, completed and
  removed on exit. `enabled(*, quiet: bool, as_json: bool, stderr_tty: bool) -> bool` is true
  only for a terminal without `--quiet` and without `--json`.
- `steersync push`, `steersync pull`, `fleet push` and `fleet pull` open the bar on stderr
  when `enabled`; fleet labels each bar `{n} of {total} {short path}`.
- With `ui.progress.learn`, each finished phase calls `record_timing(timings_path(env), f"{host}:{phase}", seconds)`.
- `mcp_server._progress_bridge` keeps a `Meter` and calls
  `ctx.report_progress(round(100 * meter.shown), 100, tick.message)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_push_ticks_are_ordered_and_end_at_one(in_project: Path, env: dict[str, str]) -> None:
    (in_project / ".kiro" / "steering" / "n.md").write_text("# N\n\nText.\n")
    ticks: list[Tick] = []
    sync.push(
        load_config(workspace_root=in_project, env=env),
        workspace_root=in_project,
        env=env,
        on_tick=ticks.append,
    )
    phases = list(dict.fromkeys(t.phase for t in ticks))
    assert phases == ["lint", "refresh", "commit", "transfer", "merge-request"]
    assert ticks[-1].phase == "merge-request" and ticks[-1].fraction == 1.0


def test_bar_completes_without_git_fractions() -> None:  # Review Focus 3
    console = Console(file=io.StringIO(), force_terminal=True, width=80)
    with bar(console, "push", PUSH, {p: 0.01 for p in PUSH}) as on_tick:
        for phase in PUSH:
            on_tick(Tick(phase, None, phase))
        on_tick(Tick("merge-request", 1.0, "pushed"))
    assert "100%" in console.file.getvalue()


def test_no_bar_without_a_terminal(runner: CliRunner, in_project: Path) -> None:
    result = runner.invoke(main, ["pull"])
    assert "%" not in result.stderr


def test_enabled() -> None:
    assert enabled(quiet=False, as_json=False, stderr_tty=True)
    assert not enabled(quiet=True, as_json=False, stderr_tty=True)
    assert not enabled(quiet=False, as_json=True, stderr_tty=True)
    assert not enabled(quiet=False, as_json=False, stderr_tty=False)
```

Also change `test_progress_bridge_never_fails_the_operation` to feed a `Tick` and assert the
reported total is 100.

- [ ] **Step 2: Run and see them fail** (`uv run pytest tests/test_sync.py tests/test_progress_ui.py tests/test_mcp_server.py -v`).

- [ ] **Step 3: Implement**

Replace each `step(n, total, text)` call in `sync.py` with the matching tick; pass
`on_progress` into `gitops` for the refresh and the push.

- [ ] **Step 4: Run the suite** (`uv run pytest -v`): PASS.

- [ ] **Step 5: Commit** `feat: push and pull show a progress bar with real git percentages`

---

## Phase 3: the fleet application

### Task 6: View model, application shell and plain fallback

**Files:**
- Create: `src/steersync/fleet_view.py`, `src/steersync/fleet_app.py`, `src/steersync/resources/fleet.tcss`
- Modify: `pyproject.toml` (dependencies), `uv.lock`
- Modify: `src/steersync/fleet.py` (`RepoStatus.merge_request_iid`, merge request lookup in `collect`)
- Modify: `src/steersync/fleet_ui.py` (`table` uses the shared cells; `HEADINGS`)
- Modify: `src/steersync/cli_fleet.py` (bare `fleet`, `--plain`)
- Test: `tests/test_fleet_view.py`, `tests/test_fleet_app.py`, `tests/test_fleet.py`

**Interfaces:**
- Consumes: `RepoStatus.proposals` (Task 2), `UiConfig` (Task 3).
- Produces in `fleet.py`: `RepoStatus.merge_request_iid: int | None = None`. In `collect`,
  once per remote and only when `gitlab.token_available(config, env)`:
  `gitlab.open_merge_requests(client)`, then for each row with a `proposal` set
  `merge_request` (URL) and `merge_request_iid`. Any `SteersyncError` there is logged at
  DEBUG and leaves both `None`.
- Produces in `fleet_view.py` (all pure):

```python
Action = Literal["push", "pull", "overwrite"]
Mode = Literal["tui", "plain"]

class RowRun(NamedTuple):
    status: Literal["queued", "running", "done", "failed", "skipped"]
    shown: float
    message: str

class View(NamedTuple):
    report: FleetReport
    selected: frozenset[str] = frozenset()
    query: str = ""
    runs: Mapping[str, RowRun] = MappingProxyType({})

GLYPH: Mapping[str, str]  # error ✗, diverged ⇅, local-ahead ↑, central-ahead ↓, proposed ◆, in-sync ✓, unconfigured ?, missing ∅

def rows(view: View) -> tuple[RepoStatus, ...]
def toggle(view: View, path: str) -> View
def select_actionable(view: View) -> View
def reason(row: RepoStatus, action: Action) -> str | None
def targets(view: View, action: Action, cursor: str | None) -> tuple[RepoStatus, ...]
def state_cell(row: RepoStatus) -> tuple[str, str]     # ("↑ local-ahead", style)
def count_cell(counts: Counts) -> str                  # "+31 ~0 -0" or "·"
def proposal_cell(row: RepoStatus) -> str              # "!9", else "8 open", else ""
def headline(view: View) -> str                        # "3 repositories · 1 needs attention · 1 selected"
def detail_lines(row: RepoStatus, home: str, *, limit: int = 200) -> list[str]
def layout(width: int) -> Literal["side", "below", "hidden"]   # >=120, 80..119, <80
def ui_mode(configured: str, *, stdin_tty: bool, stdout_tty: bool, plain_flag: bool, env: Mapping[str, str]) -> Mode
```

  - `rows` filters by `query` (case folded substring of path or project) and keeps report order.
  - `select_actionable` selects every non global row in `local-ahead`, `central-ahead` or
    `diverged`; when exactly those are already selected it returns an empty selection.
  - `reason`: `push` is `fleet.push_reason`, `pull` is `fleet.pull_reason`, `overwrite` is the
    pull reason or `"no local edits to overwrite"` when `row.conflicts` is empty.
  - `targets`: the selected rows with `reason(...) is None`; when nothing is selected, the
    cursor row if eligible.
  - `proposal_cell`: `!{iid}` when `merge_request_iid`; else `{n} open` when `proposals`.
  - `ui_mode` is `plain` when `plain_flag`, or `configured == "plain"`, or either stream is not
    a TTY, or `TERM` is empty or `dumb`, or `CI` or `STEERSYNC_PLAIN` is set to a true value.
    Otherwise `tui`.
- Produces in `fleet_app.py`:

```python
class Deps(NamedTuple):
    collect: Callable[[bool], FleetReport]                    # include_global -> fresh report
    run: Callable[[Action, RepoStatus, OnTick], Outcome]
    open_url: Callable[[str], object]
    copy: Callable[[str], None]
    version: str
    home: str
    ui: UiConfig
    include_global: bool

class FleetApp(App[list[Outcome]]): ...       # FleetApp(deps); exits with the session's outcomes
    view: View                                # the current view model; every widget is drawn from it
def run(deps: Deps) -> list[Outcome]
```

  Widgets: `Static#headline`, `DataTable#repos` (cursor type row, zebra), `Static#empty`
  (the hint, shown instead of the table when there are no repositories), `Static#detail`,
  `ProgressBar#total` with `Static#status`, `Footer`, hidden `RichLog#log`, `Input#filter`.
  Bindings exactly as section 6. This task wires `space`, `a`, `enter`, `d`, `/`, `g`, `r`,
  `m`, `L`, `?`, `q`; Task 7 adds `p`, `l`, `o`, `y`.
- `cli_fleet.fleet` gains `--plain`; bare `fleet` runs `fleet_app.run(...)` when
  `ui_mode(...) == "tui"`, else `fleet_status`. `fleet_app` and `textual` are imported only
  on that branch.
- `fleet_ui.table` builds its cells from `fleet_view.state_cell`, `count_cell` and
  `proposal_cell`; `HEADINGS` becomes `("#", "Repository", "Project", "State", "Push",
  "Pull", "Proposal")`; errors are listed under the table as `{path}: {error}`, one line each.

- [ ] **Step 1: Write the failing tests**

```python
def view_of(fleet_env: dict[str, Path]) -> View:
    return View(fleet.collect(registry.load(registry_path(os.environ)).paths(), os.environ))


def test_select_actionable_skips_global_and_toggles(
    fleet_env: dict[str, Path], config_file: Path
) -> None:
    report = fleet.collect(
        registry.load(registry_path(os.environ)).paths(), os.environ, include_global=True
    )
    once = select_actionable(View(report))
    states = {r.state for r in report.repositories if r.path in once.selected}
    assert states == {"local-ahead", "central-ahead", "diverged"}
    assert fleet.GLOBAL_PATH not in once.selected
    assert select_actionable(once).selected == frozenset()


def test_targets_fall_back_to_the_cursor(fleet_env: dict[str, Path]) -> None:
    view = view_of(fleet_env)
    ahead = str(fleet_env["ahead"].resolve())
    assert [r.path for r in targets(view, "push", ahead)] == [ahead]
    assert targets(view, "push", str(fleet_env["same"].resolve())) == ()


def test_cells() -> None:
    assert count_cell(Counts()) == "·"
    assert count_cell(Counts(31, 0, 0)) == "+31 ~0 -0"
    row = RepoStatus(path="/r", project="p", remote="u", state="proposed", merge_request_iid=9)
    assert proposal_cell(row) == "!9"
    assert state_cell(row)[0] == "◆ proposed"


@pytest.mark.parametrize(("width", "expected"), [(140, "side"), (100, "below"), (60, "hidden")])
def test_layout(width: int, expected: str) -> None:
    assert layout(width) == expected


def test_ui_mode() -> None:  # Review Focus 2
    tty = {"stdin_tty": True, "stdout_tty": True, "plain_flag": False}
    assert ui_mode("auto", env={"TERM": "xterm-256color"}, **tty) == "tui"
    assert ui_mode("auto", env={"TERM": "dumb"}, **tty) == "plain"
    assert ui_mode("auto", env={"TERM": "xterm", "CI": "true"}, **tty) == "plain"
    assert (
        ui_mode("tui", env={"TERM": "xterm"}, stdin_tty=True, stdout_tty=False, plain_flag=False)
        == "plain"
    )
    assert (
        ui_mode("auto", env={"TERM": "xterm"}, stdin_tty=True, stdout_tty=True, plain_flag=True)
        == "plain"
    )


def test_bare_fleet_without_a_terminal_never_starts_the_app(  # Review Focus 2
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("steersync.fleet_app.run", lambda deps: pytest.fail("application started"))
    result = CliRunner().invoke(main, ["fleet"])
    assert result.exit_code == 0 and "Repository" in result.output


def app_for(fleet_env: dict[str, Path], calls: list[tuple[str, str]] | None = None) -> FleetApp:
    paths = registry.load(registry_path(os.environ)).paths()

    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        (calls if calls is not None else []).append((action, row.path))
        on_tick(Tick("merge-request" if action == "push" else "apply", 1.0, "done"))
        return Outcome(
            path=row.path,
            project=row.project,
            action="push" if action == "push" else "pull",
            status="done",
            detail="ok",
        )

    return FleetApp(
        Deps(
            collect=lambda g: fleet.collect(paths, os.environ, include_global=g),
            run=run,
            open_url=lambda url: None,
            copy=lambda text: None,
            version="0.12.0",
            home=str(Path.home()),
            ui=Config().ui,
            include_global=False,
        )
    )


def test_table_detail_and_filter(fleet_env: dict[str, Path]) -> None:
    async def scenario() -> None:
        app = app_for(fleet_env)
        async with app.run_test(size=(140, 30)) as pilot:
            table = app.query_one("#repos", DataTable)
            assert table.row_count == 7
            assert all(not row.is_global() for row in rows(app.view))
            assert headline(app.view).startswith("7 repositories")
            assert app.query_one("#detail").display
            await pilot.press("/", *"ahead", "enter")
            assert table.row_count == 1

    asyncio.run(scenario())


def test_narrow_terminal_and_resize(fleet_env: dict[str, Path]) -> None:  # Review Focus 1
    async def scenario() -> None:
        app = app_for(fleet_env)
        async with app.run_test(size=(60, 16)) as pilot:
            assert not app.query_one("#detail").display
            await pilot.resize_terminal(140, 40)
            await pilot.pause()
            assert app.query_one("#detail").display

    asyncio.run(scenario())


def test_empty_registry_shows_the_hint(
    env: dict[str, str], config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))

    async def scenario() -> None:
        app = app_for({})
        async with app.run_test(size=(100, 20)):
            assert app.query_one("#empty").display
            assert not app.query_one("#repos").display

    asyncio.run(scenario())
```

- [ ] **Step 2: Run and see them fail** (`uv run pytest tests/test_fleet_view.py tests/test_fleet_app.py -v`).

- [ ] **Step 3: Add the dependency** (`uv add "textual>=8.2,<9"`, raise rich to `>=14.2,<16`, `uv lock`).

- [ ] **Step 4: Implement `fleet_view.py`** until `tests/test_fleet_view.py` passes.

- [ ] **Step 5: Implement `fleet_app.py` and `fleet.tcss`**

Collect in a thread worker so the first paint is immediate (the table shows
`Reading the central repository…` until it arrives). `on_resize` applies `layout(width)` by
toggling CSS classes. A logging handler writes records to `#log` while the application runs
and the previous handlers return on exit. The theme comes from `deps.ui.theme`.

- [ ] **Step 6: Wire `cli_fleet.fleet` and restyle `fleet_ui.table`**; update `test_table_never_crops_the_note` and `test_status_table_and_filter` for the `Proposal` column.

- [ ] **Step 7: Run the suite** (`uv run pytest -v`): PASS.

- [ ] **Step 8: Commit** `feat!: steersync fleet opens a full screen application`

### Task 7: Push, pull and overwrite inside the application, with live progress

**Files:**
- Modify: `src/steersync/fleet_app.py`, `src/steersync/fleet_view.py`, `src/steersync/resources/fleet.tcss`
- Modify: `src/steersync/gitops.py` (live process registry)
- Modify: `src/steersync/cli_fleet.py` (build `Deps.run`, print the summary, exit code)
- Test: `tests/test_fleet_app.py`, `tests/test_gitops.py`

**Interfaces:**
- Consumes: `fleet.push_one`, `fleet.pull_one` with `on_tick` (Task 5); `Meter`, `advance`,
  `read` (Task 3); `Deps` (Task 6).
- Produces in `gitops.py`: every process started by `_execute` is registered while it runs;
  `terminate_running() -> int` ends every registered process group and returns how many.
- Produces in `fleet_view.py`:
  `with_run(view: View, path: str, run: RowRun) -> View`,
  `total_fraction(view: View, paths: Sequence[str]) -> float` (mean of `shown`, finished rows
  count 1.0), `toast_text(action: Action, outcomes: Sequence[Outcome]) -> str`
  (`"Pushed 4 · failed 1"`, `"Pulled 2"`, skipped counted when present),
  `bar_text(fraction: float, width: int = 12) -> str` (`"━━━━━━━╸──── 62%"`).
- `Deps.run` in `cli_fleet`: `push` calls `fleet.push_one`, `pull` calls
  `fleet.pull_one(overwrite=False)`, `overwrite` calls `fleet.pull_one(overwrite=True)`.
- Behaviour, exactly as section 6: `p` and `l` start at once on `targets(...)`; `o` opens
  `OverwriteScreen(ModalScreen[bool])` with at most 15 file names then `and {n} more`, the
  sentence `A backup is taken first. Undo with: steersync restore <backup id>`, buttons
  `#cancel` (focused) and `#overwrite`; escape cancels. Rows run one after another in one
  thread worker. While it runs, `check_action` disables `push`, `pull`, `overwrite` and
  `refresh`. The first `q` sets a stop flag and calls `gitops.terminate_running()`; rows not
  started get `RowRun("skipped", 0.0, "interrupted")`. After the batch the report is collected
  again with a refresh and failed rows keep their `RowRun`.
- `y` copies `Outcome.rerun` of the cursor row through `deps.copy`.
- `cli_fleet.fleet` prints `cli_fleet_actions._summary(outcomes, as_json=False)` after the
  application exits and exits with `EXIT_PARTIAL` when any outcome failed.

- [ ] **Step 1: Write the failing tests**

```python
def test_push_needs_no_confirmation(fleet_env: dict[str, Path]) -> None:
    calls: list[tuple[str, str]] = []

    async def scenario() -> None:
        app = app_for(fleet_env, calls)
        async with app.run_test(size=(140, 30)) as pilot:
            await pilot.press("a", "p")
            await app.workers.wait_for_complete()
            assert len(app.screen_stack) == 1  # no modal was shown

    asyncio.run(scenario())
    assert ("push", str(fleet_env["ahead"].resolve())) in calls
    assert all(action == "push" for action, _ in calls)


def test_overwrite_asks_once_and_defaults_to_cancel(fleet_env: dict[str, Path]) -> None:
    calls: list[tuple[str, str]] = []

    async def scenario() -> None:
        app = app_for(fleet_env, calls)
        async with app.run_test(size=(140, 30)) as pilot:
            await pilot.press("a", "o")
            assert isinstance(app.screen, OverwriteScreen)
            await pilot.press("enter")          # the focused button is Cancel
            assert calls == []
            await pilot.press("o")
            await pilot.click("#overwrite")
            await app.workers.wait_for_complete()

    asyncio.run(scenario())
    assert calls == [("overwrite", str(fleet_env["both"].resolve()))]


def test_one_failure_does_not_stop_the_rest(fleet_env: dict[str, Path]) -> None:  # Review Focus 4
    # Deps.run returns status "failed" for the first row and "done" for the others
    # assert: every target was run; the failed row's State cell starts with "✗ failed";
    # app.return_value holds one failed Outcome; toast text == toast_text("pull", outcomes)


def test_first_quit_skips_the_rest_and_ends_git(fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:  # Review Focus 5
    # Deps.run blocks on a threading.Event for the first row; press "q"; release the event
    # assert: gitops.terminate_running was called once (monkeypatched counter);
    # remaining rows have RowRun.status == "skipped" and message == "interrupted"; the application is still open;
    # a second "q" exits


def test_total_reaches_one_hundred_without_fractions(fleet_env: dict[str, Path]) -> None:  # Review Focus 3
    # Deps.run emits only Tick(phase, None, "") and returns "done"
    # assert: app.query_one("#total", ProgressBar).percentage == 1.0 after the worker completes


def test_bar_text() -> None:
    assert bar_text(0.0).endswith(" 0%") and bar_text(1.0).endswith("100%")


@posix_only
def test_terminate_running_ends_the_process_group(tmp_path: Path, env: dict[str, str]) -> None:
    # config.git.binary points at a script that sleeps 60 s; run_git in a thread; terminate_running() == 1;
    # the thread ends with GitError within 5 s
```

Write the three outlined scenarios in full, in the style of the two complete ones.

- [ ] **Step 2: Run and see them fail** (`uv run pytest tests/test_fleet_app.py tests/test_gitops.py -v`).

- [ ] **Step 3: Implement the live process registry and `terminate_running`** (a module level set guarded by a lock; this is the one piece of shared mutable state, documented as such).

- [ ] **Step 4: Implement the actions, the modal, the row bars and the total bar**

Worker thread to interface: `app.call_from_thread`. A `set_interval(0.2, ...)` timer calls
`progress.read` for the running row so timed phases move between ticks.

- [ ] **Step 5: Run the suite**: PASS.

- [ ] **Step 6: Commit** `feat: push, pull and overwrite in the fleet application with live progress`

### Task 8: Remove the old loop; documentation and screenshot

**Files:**
- Modify: `src/steersync/cli_fleet_actions.py` (delete `overview`, `interactive`, `Prompts`, `questionary_prompts`, `PUSH`, `PULL`, `DETAILS`, `REFRESH`, `QUIT`, `Build`)
- Modify: `src/steersync/fleet_ui.py` (delete `choose_repositories`, `details`, `Ask`)
- Modify: `tests/test_fleet_actions.py` (delete the overview tests)
- Create: `scripts/fleet_screenshot.py`, `docs/images/fleet.svg`
- Modify: `README.md`, `docs/fleet.md`, `docs/commands.md`, `docs/configuration.md`, `CHANGELOG.md`

**Interfaces:**
- Consumes: `FleetApp`, `Deps`.
- Produces: `scripts/fleet_screenshot.py OUT.svg` builds a `FleetReport` in memory (five
  invented repositories on `gitlab.example.com`, one of each main state), runs the
  application with `run_test(size=(132, 24))` and writes `app.export_screenshot()`.

- [ ] **Step 1: Delete the listed code and tests; run `uv run pytest -v` and `uv run mypy`**: PASS, nothing imports the removed names.
- [ ] **Step 2: Write `scripts/fleet_screenshot.py`, generate `docs/images/fleet.svg`, show it at the top of `README.md` and `docs/fleet.md`.**
- [ ] **Step 3: Rewrite the "Pushing and pulling" part of `docs/fleet.md`**: the key table from section 6, the single question (`o`), `--plain`, `ui.mode`, `ui.theme`, the progress model in four sentences.
- [ ] **Step 4: `CHANGELOG.md`**: under Unreleased, `### Changed (breaking)` for the application and `status`, `### Added` for progress.
- [ ] **Step 5: Commit** `docs: fleet application, keys and screenshot`

---

## Phase 4: fewer stale proposals

### Task 9: A new proposal replaces your earlier ones

**Files:**
- Modify: `src/steersync/config.py` (`BranchConfig.supersede_own: bool = True`), `resources/default_config.yaml`
- Modify: `src/steersync/gitops.py` (`delete_remote_branch`)
- Modify: `src/steersync/gitlab.py` (`close_merge_request`)
- Modify: `src/steersync/sync.py` (`_push_unlocked`, `PushResult.superseded`)
- Modify: `src/steersync/cli.py`, `src/steersync/fleet_plan.py`, `src/steersync/mcp_tools.py` (`PushReport.superseded`), `docs/pushing.md`
- Test: `tests/test_sync.py`, `tests/test_gitlab.py`

**Interfaces:**
- Produces: `gitops.delete_remote_branch(config, url, branch, *, env) -> None`
  (`git push --no-verify -- {url} :refs/heads/{branch}` with `retries=config.git.retries`).
- Produces: `gitlab.close_merge_request(client, iid: int, note: str) -> None` (a note, then
  `PUT merge_requests/{iid}` with `state_event=close`).
- Produces: `own_earlier(config, project: str, user: str, branches: Sequence[str], current: str) -> tuple[str, ...]`
  in `sync.py`: the branches other than `current` whose name equals
  `gitops.build_branch_name(config, project=project, user=user, content_hash=h)` for some hash
  `h` of `config.branch.hash_length` hexadecimal characters. Another user's branch, or a
  branch with another user spelling, never matches.
- After a push that succeeded and only when `branch.supersede_own`: with a token, close the
  open merge request of each earlier branch with the note `Superseded by {new merge request
  URL or branch}`; then delete the branch. Any failure is one `log.warning` line and never
  fails the push. `--dry-run` lists what would be replaced. `PushResult.superseded` holds the
  deleted names and they are removed from `existing_branches`.
- Output: one line, `replaced {n} earlier proposal(s) of yours`.
- `test_other_proposals_are_one_line` (Task 1) then needs `branch.supersede_own: false` in its
  configuration file, or earlier proposals no longer exist to be counted.

- [ ] **Step 1: Write the failing tests**

```python
def test_second_push_replaces_the_first(in_project: Path, central: Path, env: dict[str, str]) -> None:
    config = load_config(workspace_root=in_project, env=env)
    note = in_project / ".kiro" / "steering" / "note.md"
    note.write_text("# Note\n\nOne.\n")
    first = sync.push(config, workspace_root=in_project, env=env)
    note.write_text("# Note\n\nTwo.\n")
    second = sync.push(config, workspace_root=in_project, env=env)
    remaining = git("for-each-ref", "--format=%(refname:short)", "refs/heads/kiro-config/", cwd=central, env=env).splitlines()
    assert remaining == [second.branch]
    assert second.superseded == (first.branch,)
    assert second.existing_branches == ()


def test_supersede_can_be_switched_off(...) -> None:
    # branch.supersede_own: false in the configuration file -> both branches remain, superseded == ()


def test_other_users_proposals_are_kept(...) -> None:
    # a branch kiro-config/{project}/someoneelse-0a1b2c3d created directly on the central repository survives


def test_own_earlier_matches_only_this_user() -> None:
    config = Config()
    mine = gitops.build_branch_name(config, project="team/app", user="jdoe", content_hash="3580d539")
    current = gitops.build_branch_name(config, project="team/app", user="jdoe", content_hash="2242b349")
    other = "kiro-config/team/app/jdoe-corp-example-net-bb86599c"
    assert own_earlier(config, "team/app", "jdoe", [mine, current, other], current) == (mine,)
```

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.** Before coding, confirm in the GitLab documentation that deleting a source branch closes its open merge request; if it does, keep the explicit close anyway for the note.
- [ ] **Step 4: Run `uv run pytest tests/test_sync.py tests/test_gitlab.py tests/test_fleet_actions.py -v`**: PASS.
- [ ] **Step 5: Commit** `feat: a new proposal replaces your earlier ones for the same project`

---

## Phase 5: HTTPS remotes

### Task 10: HTTPS failures explain themselves; token authentication as an opt in

**Files:**
- Modify: `src/steersync/config.py` (`GitConfig.https_token_auth: bool = False`), `resources/default_config.yaml`
- Modify: `src/steersync/gitops.py` (`https_auth_env`, `auth_hint`, `git_environment`, error text in `run_git`)
- Modify: `src/steersync/sync.py` (`_cache_git_env` passes the token variables), `src/steersync/logging_utils.py` (`redact`)
- Modify: `src/steersync/cli.py` (`doctor`: a `transport` check), `src/steersync/mcp_tools.py` (`DoctorReport.transport`)
- Modify: `docs/configuration.md`, `docs/getting-started.md`
- Test: `tests/test_gitops.py`, `tests/test_hardening.py`, `tests/test_cli.py`

**Interfaces:**
- Produces: `gitops.https_auth_env(url: str, token: str, *, start: int = 0) -> dict[str, str]`:
  empty for a URL that is not `https://`; else
  `GIT_CONFIG_KEY_{start}=http.https://{host}/.extraHeader` and
  `GIT_CONFIG_VALUE_{start}=Authorization: Basic {base64("oauth2:" + token)}`, with
  `GIT_CONFIG_COUNT` set by the caller. `git_environment(base, *, hooks_dir=None, extra_config: Sequence[tuple[str, str]] = ())`
  composes every pair and the count, so the hooks path and the header can coexist.
- Used only when `git.https_token_auth` is true, the central URL is HTTPS and
  `env[config.gitlab.token_env]` is not empty. The header is scoped to the central host and
  never placed in argv.
- Produces: `gitops.auth_hint(stderr: str, url: str) -> str | None`:
  - HTTPS and `Authentication failed`, `HTTP Basic: Access denied` or
    `could not read Username`: `git has no credential for {host}: configure a git credential
    helper and sign in once, or set git.https_token_auth: true to use ${token_env}`.
  - SSH and `Permission denied (publickey)`: `no SSH key was accepted by {host}: load a key
    into ssh-agent, or use the HTTPS URL https://{host}/{path}.git`.
  - SSH and `connection to {host} port 22 timed out` or `Connection refused`:
    `port 22 to {host} is blocked: use the HTTPS URL https://{host}/{path}.git
    (steersync setup --remote ...)`.
  `run_git` appends the hint to the `GitError` text. These failures are not transient and are
  never retried.
- `logging_utils.redact` masks `Authorization: Basic ...` and `GIT_CONFIG_VALUE_n` values.
- `doctor` prints one `transport` line: scheme, host, whether a credential source exists
  (helper configured, or token authentication on with the variable set, or SSH agent
  reachable), the proxy in effect, and the result of `git ls-remote --heads` with a 15 s limit.
- Before writing the message for token authentication, read the GitLab token scope
  documentation and name the scope git over HTTPS needs (`write_repository`, or `api` if the
  documentation says it is enough).

- [ ] **Step 1: Write the failing tests**

```python
def test_https_auth_env_is_scoped_and_encoded() -> None:
    found = gitops.https_auth_env("https://gitlab.example.com/team/repo.git", "glpat-abc")
    assert found["GIT_CONFIG_KEY_0"] == "http.https://gitlab.example.com/.extraHeader"
    assert (
        found["GIT_CONFIG_VALUE_0"]
        == "Authorization: Basic " + base64.b64encode(b"oauth2:glpat-abc").decode()
    )
    assert gitops.https_auth_env("git@gitlab.example.com:team/repo.git", "glpat-abc") == {}


def test_git_environment_composes_config_pairs(tmp_path: Path) -> None:
    env = gitops.git_environment(
        {},
        hooks_dir=tmp_path,
        extra_config=[("http.https://h/.extraHeader", "Authorization: Basic eA==")],
    )
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert {env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_KEY_1"]} == {
        "core.hooksPath",
        "http.https://h/.extraHeader",
    }


@pytest.mark.parametrize(
    ("stderr", "url", "fragment"),
    [
        ("remote: HTTP Basic: Access denied", "https://h/t/r.git", "git.https_token_auth"),
        (
            "fatal: could not read Username for 'https://h': terminal prompts disabled",
            "https://h/t/r.git",
            "credential helper",
        ),
        ("git@h: Permission denied (publickey).", "git@h:t/r.git", "https://h/t/r.git"),
        ("ssh: connect to host h port 22: Connection refused", "git@h:t/r.git", "port 22"),
    ],
)
def test_auth_hint(stderr: str, url: str, fragment: str) -> None:
    assert fragment in (gitops.auth_hint(stderr, url) or "")


def test_auth_failures_are_not_transient() -> None:
    assert not gitops.is_transient("remote: HTTP Basic: Access denied")
    assert not gitops.is_transient("git@h: Permission denied (publickey).")


def test_token_header_is_redacted() -> None:
    assert "Zm9v" not in redact("Authorization: Basic Zm9v")
```

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.** Retry behaviour does not change (`test_auth_failures_are_not_transient` passes today and pins it); the work is the hint, the header and the `doctor` line.
- [ ] **Step 4: Run `uv run pytest tests/test_gitops.py tests/test_hardening.py tests/test_cli.py -v`**: PASS.
- [ ] **Step 5: Document** in `docs/configuration.md`: both transports, how each authenticates, the opt in, proxies (`HTTPS_PROXY`) and a company certificate authority (`git config http.sslCAInfo`, `SSL_CERT_FILE` for the GitLab API).
- [ ] **Step 6: Commit** `feat: HTTPS remotes explain authentication failures; optional token authentication`

---

## Phase 6: Kiro CLI 3.8.1

### Task 11: `SubagentStop` and minimum versions per trigger

**Files:**
- Modify: `src/steersync/kiro_rules.py` (`HOOK_TRIGGERS`, new rule), `src/steersync/schema/hook.py` (`Trigger`)
- Modify: `src/steersync/config.py` (`LintConfig.hook_trigger_min_cli`), `resources/default_config.yaml`
- Modify: `schemas/hook.schema.json` (regenerated), `docs/validation.md`, `docs/kiro.md`
- Test: `tests/test_kiro_rules.py`, `tests/test_schema_rules.py`, golden files under `tests/golden/hooks`

**Interfaces:**
- `"SubagentStop"` joins `HOOK_TRIGGERS` and `Trigger`. It accepts a matcher (a regular
  expression on the agent name), so it stays out of `_NO_MATCHER_TRIGGERS`.
- Configuration: `lint.hook_trigger_min_cli: {PreCompact: "3.1.0", PostCompact: "3.1.0",
  PermissionRequest: "3.4.0", SubagentStop: "3.6.0"}`.
- Produces: `kiro_rules.hook_min_version_issues(hook: Mapping[str, Any], label: str, minimums: Mapping[str, str], baseline: str) -> list[Issue]`.
  Rule `hook-min-version` (warning) when the trigger's minimum is above `baseline`. Message:
  `{label}: {trigger} needs Kiro CLI {minimum}; kiro.min_cli_version is {baseline}, so older
  installs skip this hook`.
- `lint.LintContext` gains `min_cli_version: str`, filled from `config.kiro.min_cli_version`
  where the context is built; `lint._profile_hooks` calls the new function for standalone
  hooks and the agent profile calls it for inline hooks.

- [ ] **Step 1: Write the failing tests**

```python
HOOK = {
    "name": "check",
    "trigger": "SubagentStop",
    "matcher": "reviewer.*",
    "action": {"type": "command", "command": "true"},
}
MINIMUMS = {"PermissionRequest": "3.4.0", "SubagentStop": "3.6.0"}


def test_subagent_stop_is_a_trigger() -> None:
    issues = hook_entry_issues(HOOK, "hooks[0]", standalone=True)
    assert [i for i in issues if i.rule == "hook-trigger"] == []


def test_hook_min_version_warns_below_the_trigger_minimum() -> None:
    found = hook_min_version_issues(HOOK, "hooks[0]", MINIMUMS, "3.1.0")
    assert len(found) == 1 and found[0].severity == "warning" and "3.6.0" in found[0].message
    assert hook_min_version_issues(HOOK, "hooks[0]", MINIMUMS, "3.6.0") == []
    assert hook_min_version_issues({**HOOK, "trigger": "Stop"}, "hooks[0]", MINIMUMS, "3.1.0") == []
```

Use the field names of the real `Issue` record.

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement; regenerate the schema** (`uv run steersync schema export`) **and the golden files** (`STEERSYNC_UPDATE_GOLDEN=1 uv run pytest tests/test_golden.py`), then review the diff.
- [ ] **Step 4: Run `uv run pytest tests/test_kiro_rules.py tests/test_schema_rules.py tests/test_golden.py -v`**: PASS.
- [ ] **Step 5: Commit** `feat: SubagentStop hooks and a minimum Kiro version per trigger`

### Task 12: The `review` collection

**Files:**
- Modify: `resources/default_config.yaml` (collection, `lint.kiro_limits.review_file_bytes: 131072`), `src/steersync/config.py` (`KiroLimitsConfig`)
- Modify: `src/steersync/lint.py` and `src/steersync/kiro_rules.py` (profile `review`)
- Modify: `src/steersync/cli.py` (`review_reminder`, beside `knowledge_reminder`), `src/steersync/mcp_server.py` (`Collections` description, `SERVER_INSTRUCTIONS`)
- Modify: `docs/central-layout.md`, `docs/kiro.md`, `docs/validation.md`
- Create: `tests/golden/review/REVIEW.md`, `tests/golden/review/REVIEW_RULES.yaml`, `tests/golden/review.expected.json`, `tests/golden/review-bad/REVIEW_RULES.yaml`, `tests/golden/review-bad.expected.json`
- Test: `tests/test_kiro_collections.py`, `tests/test_golden.py`

**Interfaces:**
- Collection, off by default because the feature is a preview:

```yaml
  review:
    enabled: false
    description: Kiro reviewer guidance (REVIEW.md) and rules (REVIEW_RULES.yaml) at the repository root
    workspace_path: .
    global_path: null
    central_dir: review
    include: ["REVIEW.md", "REVIEW_RULES.yaml"]
    lint: review
    git_exclude: false
```

- Profile `review`: `REVIEW.md` gets the `markdown` profile; both files get `review-size`
  (error) above `lint.kiro_limits.review_file_bytes`; `REVIEW_RULES.yaml` gets
  `review-rules-shape` (error) unless it parses as a YAML mapping. The forbidden patterns
  apply as everywhere.
- Key level checks for `REVIEW_RULES.yaml`: read the field reference in the README of
  `github.com/kirodotdev/kiro-reviewer-action` first. If it lists the keys, add
  `lint.review_rule_keys` (a list in configuration) and `review-unknown-key` (warning). If it
  does not, ship the two rules above only and say so in `docs/validation.md`.
- `cli.review_reminder(result: sync.PullResult) -> str | None`: after a pull that wrote
  either file, `REVIEW files changed: commit them. Kiro reads them from the point where a
  branch split from its base, so they apply after they merge.`

- [ ] **Step 1: Write the failing tests** (collection round trip in `tests/test_kiro_collections.py` with `enabled: true`: pull writes both files to the repository root, push proposes an edit; golden cases as listed; `review_reminder` returns the sentence only when a review file was written).
- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `uv run pytest tests/test_kiro_collections.py tests/test_golden.py tests/test_collections.py -v`**: PASS.
- [ ] **Step 5: Commit** `feat: optional review collection for Kiro reviewer files`

### Task 13: Verified Kiro version, settings keys, hook output bound

**Files:**
- Modify: `src/steersync/config.py` (`KiroConfig.verified_cli_version: str = "3.8.1"`), `resources/default_config.yaml`
- Modify: `src/steersync/kiro_version.py` (`KiroStatus.newer_than_verified`, `_kiro_lines` in `cli.py`), `src/steersync/mcp_tools.py` (`KiroReport`)
- Modify: `src/steersync/kiro_rules.py` (`mcp_issues`, `GLOBAL_ONLY_CLI_KEYS`)
- Create: `tests/golden/cli-settings/` case with `compaction.autoCompactionThreshold`
- Modify: `docs/kiro.md` (the release table from section 2)
- Test: `tests/test_kiro_version.py`, `tests/test_kiro_rules.py`, `tests/test_cli.py`

**Interfaces:**
- `KiroStatus.newer_than_verified: bool`; `doctor --kiro` adds an information line, never a
  problem and never an exit code: `steersync {version} was checked against Kiro CLI
  {verified}; you run {installed}. Newer Kiro features may not be linted yet.`
- `mcp_issues`: `requestTimeout` joins `timeout` and `timeoutMs` under `mcp-timeout`;
  `oauthScopes` must be a list of strings (`mcp-shape`).
- Read https://kiro.dev/docs/cli/reference/settings/ and add every key it marks as global
  only to `GLOBAL_ONLY_CLI_KEYS` (check `auth.portalUrl`, `chat.keybindings.viewDiagram`,
  `chat.terminalTitle`). A workspace `cli.json` with `compaction.autoCompactionThreshold`
  passes.
- The session hook command (`pull --quiet --best-effort`) prints at most 3,000 characters:
  Kiro CLI 3.6.0 passes only the start of longer hook output to the agent.

- [ ] **Step 1: Write the failing tests**

```python
def test_newer_kiro_is_information_not_a_problem() -> None:
    status = detect(
        {},
        min_cli_version="3.1.0",
        min_ide_version="1.4.86",
        verified_cli_version="3.8.1",
        legacy_keys={},
        run=lambda args: (0, "kiro-cli 3.9.0"),
        which=lambda name: "/usr/bin/kiro-cli",
    )
    assert status.newer_than_verified
    assert all("3.8.1" not in line for line in problems(status))


def test_mcp_request_timeout_and_scopes() -> None:
    bad = {"mcpServers": {"s": {"command": "x", "requestTimeout": 0, "oauthScopes": "read"}}}
    assert {i.rule for i in mcp_issues(bad)} == {"mcp-timeout", "mcp-shape"}


def test_session_hook_output_is_bounded(runner: CliRunner, in_project: Path) -> None:
    result = runner.invoke(main, ["pull", "--quiet", "--best-effort"])
    assert len(result.output) <= 3000
```

`detect` gains the keyword `verified_cli_version: str`; its callers pass
`config.kiro.verified_cli_version`.

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `uv run pytest tests/test_kiro_version.py tests/test_kiro_rules.py tests/test_golden.py -v`**: PASS.
- [ ] **Step 5: Commit** `feat: Kiro CLI 3.8.1 verified; MCP timeout and scope checks`

---

## Phase 7: MCP resilience

### Task 14: Error boundary and time budget

**Files:**
- Create: `src/steersync/budget.py`
- Modify: `src/steersync/config.py` (new `McpConfig`; `Config.mcp`), `resources/default_config.yaml`
- Modify: `src/steersync/mcp_server.py` (`_run`), `src/steersync/mcp_tools.py` (`load`), `src/steersync/mcp_plans.py`
- Modify: `src/steersync/hooks.py` (MCP entry reads the configured timeouts), `src/steersync/cli.py` (`_hook_budget` uses `budget.fit`)
- Test: `tests/test_budget.py`, `tests/test_mcp_server.py`, `tests/test_hooks.py`

**Interfaces:**
- Configuration:

```yaml
mcp:
  startup_timeout_ms: 60000    # "timeout" in the rendered mcp.json entry
  request_timeout_ms: 180000   # "requestTimeout" in the rendered entry
  tool_budget_seconds: 150     # each tool finishes or fails inside this
```

  `McpConfig` validates `tool_budget_seconds * 1000 < request_timeout_ms`.
- Produces: `budget.worst_case_seconds(config: Config) -> float`, the longest a push can
  take: two git network calls, each `timeout_seconds * (retries + 1)` plus the backoff sum,
  plus `gitlab.timeout_seconds * (gitlab.retries + 1)` plus its backoff sum.
  `budget.fit(config: Config, seconds: float) -> Config` lowers `git.retries`, then
  `git.timeout_seconds` (not below 5), then `gitlab.retries`, until
  `worst_case_seconds(result) <= seconds`. `cli._hook_budget` becomes
  `budget.fit(config, config.hook.timeout_seconds)`.
- `mcp_tools.load` returns `budget.fit(config, config.mcp.tool_budget_seconds)`.
- `mcp_server._run(work)`: runs `work` with
  `anyio.to_thread.run_sync(work, abandon_on_cancel=True)` inside
  `anyio.fail_after(tool_budget_seconds + 10)`. `SteersyncError` and `OSError` become
  `ToolError(str(exc))` as today; any other `Exception` is logged with its traceback to stderr
  and becomes `ToolError(f"unexpected {type(exc).__name__}: {exc}")`; `TimeoutError` calls
  `gitops.terminate_running()` and becomes `ToolError("steersync did not finish within {n} s;
  run diff_kiro_config to see what was applied")`.

- [ ] **Step 1: Write the failing tests**

```python
def test_fit_lands_inside_the_budget() -> None:
    assert budget.worst_case_seconds(Config()) > 150
    fitted = budget.fit(Config(), 150)
    assert budget.worst_case_seconds(fitted) <= 150
    assert fitted.git.timeout_seconds >= 5


def test_budget_must_be_below_the_request_timeout() -> None:
    with pytest.raises(ValidationError):
        Config.model_validate({"mcp": {"tool_budget_seconds": 200, "request_timeout_ms": 180000}})


def test_unexpected_error_is_a_tool_error(
    in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise ValueError("boom")

    monkeypatch.setattr(mcp_tools, "diff", broken)
    result = call("diff_kiro_config", {"cwd": str(in_project)})
    assert result.is_error and "unexpected ValueError: boom" in str(result.content)


def test_rendered_entry_uses_the_configured_timeouts() -> None:
    entry = hooks.mcp_server_entry(startup_timeout_ms=90000, request_timeout_ms=240000)
    assert entry["timeout"] == 90000 and entry["requestTimeout"] == 240000
```

`call` is the helper already in `tests/test_mcp_server.py`. `hooks.mcp_server_entry` gains the
two keywords (defaults 60000 and 180000); `setup_mcp_entry` and `register_mcp_server` pass
the values from `config.mcp`.

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `uv run pytest tests/test_budget.py tests/test_mcp_server.py tests/test_mcp_plans.py tests/test_hooks.py tests/test_automation.py -v`**: PASS.
- [ ] **Step 5: Commit** `fix: MCP tools stay inside a time budget and report every failure as a tool error`

### Task 15: One writer per repository; clean shutdown

**Files:**
- Modify: `src/steersync/mcp_server.py` (`_run`, `ToolSpec`, `serve`)
- Test: `tests/test_mcp_server.py`, `tests/test_registry.py`

**Interfaces:**
- Consumes: `gitops.terminate_running` (Task 7; if phase 7 lands before phase 3, implement it
  here with the test from Task 7).
- `_run(work, *, lock_key: str | None = None)`: tools with `read_only=False` pass
  `lock_key` (the resolved `cwd`, or `"*"` for `apply_plan` of a fleet plan); calls with the
  same key run one after another through an `anyio.Lock` per key. Read only tools pass none.
- `serve()` calls `gitops.terminate_running()` in a `finally`, so closing Kiro leaves no git
  or ssh process behind.
- `registry.upsert` is already atomic; pin it with a test.

- [ ] **Step 1: Write the failing tests**

```python
def test_writes_to_one_repository_run_one_after_another(
    in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    def slow_push(cwd: str | None = None, **kwargs: object) -> mcp_tools.PushReport:
        order.append("start")
        time.sleep(0.2)
        order.append("end")
        return ...  # the smallest valid PushReport

    monkeypatch.setattr(mcp_tools, "push", slow_push)
    # start two push_kiro_config calls for the same cwd concurrently through the server
    assert order == ["start", "end", "start", "end"]


def test_registry_survives_concurrent_writers(tmp_path: Path, env: dict[str, str]) -> None:
    path = tmp_path / "workspaces.json"
    repos = [make_repo(tmp_path / f"r{n}", env) for n in range(8)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda repo: registry.upsert(path, [repo], "command"), repos))
    assert len(registry.load(path).entries) == 8
```

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `uv run pytest tests/test_mcp_server.py tests/test_registry.py -v`**: PASS.
- [ ] **Step 5: Commit** `fix: MCP writes to one repository are serial; git ends with the server`

### Task 16: A real stdio session in the tests; version awareness; warm start

**Files:**
- Create: `tests/test_mcp_stdio.py`
- Modify: `src/steersync/mcp_tools.py` (`DoctorReport.installed`, `.pins`, `.pin_problem`), `src/steersync/cli.py` (`doctor`, `--check-update`)
- Modify: `src/steersync/hooks.py` (`pinned_versions`), `src/steersync/setup_plan.py` (step `mcp.warm`)
- Modify: `src/steersync/config.py` (`UpdateConfig`), `resources/default_config.yaml`, `docs/kiro.md`
- Test: `tests/test_mcp_stdio.py`, `tests/test_setup.py`, `tests/test_cli.py`

**Interfaces:**
- `tests/test_mcp_stdio.py` starts `sys.executable -m steersync mcp` through the SDK stdio
  client and proves, over the real transport: the server starts with no configuration, no
  repository, no network and no token; `tools/list` returns the 14 tools; every read only
  tool answers (a result or an error result) and the session stays usable after each error;
  nothing but protocol messages reaches stdout while a tool logs at WARNING.
- `hooks.pinned_versions(env: Mapping[str, str]) -> dict[str, str | None]`: the versions in
  `~/.kiro/hooks/steersync.json` (`hook`) and in the steersync entry of
  `~/.kiro/settings/mcp.json` (`mcp`), parsed from `steersync==X` or `steersync[mcp]==X`.
- `doctor` and `doctor_kiro_config` report the installed version and the pins, and one
  problem line when they differ: `Kiro starts steersync {pin} but {installed} is installed:
  run steersync setup --yes`.
- `steersync doctor --check-update`: one request to `update.index_url`
  (default `https://pypi.org/pypi/steersync/json`, 3 s limit, never made without the flag);
  prints `{installed} installed, {latest} available: uv tool upgrade steersync` or
  `{installed} is the newest release`; a failed request is one note line, exit code unchanged.
- `setup` plan step `mcp.warm` (safe, on by default): runs the pinned `uvx` command with
  `--version` once so the first Kiro start does not spend the 60 s startup window downloading.
  A failure is a note, not a failed step.

- [ ] **Step 1: Write the failing tests**

```python
def test_stdio_session_survives_errors(tmp_path: Path) -> None:
    async def scenario() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "steersync", "mcp"],
            env={
                "HOME": str(tmp_path),
                "PATH": os.environ["PATH"],
                "STEERSYNC_LOG_LEVEL": "WARNING",
            },
            cwd=str(tmp_path),
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert len(tools) == 14
            for name in mcp_server.READ_ONLY_TOOLS:
                await session.call_tool(name, {})  # a result or an error result, never a crash
            assert (await session.list_tools()).tools  # the session is still alive

    asyncio.run(scenario())


def test_pin_mismatch_is_reported(env: dict[str, str], tmp_path: Path) -> None:
    # write ~/.kiro/settings/mcp.json pinning steersync[mcp]==0.9.0
    assert hooks.pinned_versions(env)["mcp"] == "0.9.0"
    assert "run steersync setup --yes" in (mcp_tools.doctor(None).pin_problem or "")


def test_check_update_is_opt_in(
    runner: CliRunner, in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("network used"))
    assert runner.invoke(main, ["doctor"]).exit_code in {0, 5}
```

Use the client classes the installed MCP SDK 2.3 provides; adapt the imports to it.

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the whole suite and every check from Global Constraints**: PASS.
- [ ] **Step 5: Commit** `fix: MCP stdio session test, version pins in doctor, warm start`

---

## 7. Done means

- `steersync fleet` on a terminal opens the application in section 6; with `--plain`, a pipe
  or `CI` it prints the table. Pushing three repositories takes `a`, `p` and no answers.
- `steersync status` in a repository with 31 unpushed files prints fewer than 12 lines and
  ends with `Next: steersync push`.
- A push shows one bar from 0 to 100 percent, with the transfer part driven by git.
- A push with eight earlier proposals of the same user prints one line and leaves one branch.
- `steersync doctor` names the transport, the credential source and any version pin mismatch.
- `steersync lint` accepts a `SubagentStop` hook; the `review` collection syncs when enabled.
- The MCP server passes the stdio session test and no tool outlives its budget.
- `docs/`, `README.md` and `CHANGELOG.md` describe all of it; every check is green.
