# Build brief for Kiro CLI: the steersync CI gate for the central Kiro repository

Read this whole brief before writing code. Turn it into a Kiro spec named `ci-gate`
(`requirements.md`, `design.md`, `tasks.md`) [[1]](https://kiro.dev/docs/specs/): section 3
becomes the requirements, sections 4 to 6 the design, section 7 the tasks. Work in the
steersync repository, on a branch, one merge request per phase in section 7.

## 1. Goal

One GitLab pipeline definition that quality checks every Kiro file submitted to the central
repository:

- **Merge request pipeline:** gates every steersync proposal before review.
- **Post merge pipeline:** rechecks the whole default branch after each merge and publishes a
  catalogue.
- **Scheduled housekeeping:** a native GitLab schedule that closes superseded and stale
  proposals. No webhook receiver and no extra service.

The checks are new `steersync ci` commands, so the same rules run on a laptop and in CI.

## 2. Decisions already taken (do not reopen)

| Decision | Reason |
|---|---|
| The checks live in steersync as a `ci` command group, not in a second package | Reuses the lint engine, collection table, schemas and configuration; one pinned version for laptops and CI |
| The pipeline file lives in a separate, locked project, referenced through the central repository's "CI/CD configuration file" setting | A proposal can never weaken its own gate |
| Design for GitLab Free | Merged results pipelines and merge trains need Premium [[2]](https://docs.gitlab.com/ci/pipelines/merged_results_pipelines/); the gate compensates with an "is behind target" check and a semi linear merge method |
| Every gate job runs on every proposal; no `rules:changes` | A skipped job cannot fail, which would defeat "Pipelines must succeed" |
| CI never commits: not to the default branch, not to proposal branches | No loops, no bot push rights, no surprise for steersync's content model. Formatting failures print the diff and the fix command |
| `CI_JOB_TOKEN` for reads only; two project access tokens for writes | The job token cannot write merge request notes or labels [[3]](https://docs.gitlab.com/ci/jobs/fine_grained_permissions/) |
| Quality score and near duplicates are advisory first | Collect a month of data before gating on them |
| No LLM review step in this build | Not deterministic; needs a paid Kiro plan and data handling approval |
| `kiro-cli agent validate` is not used | User reports say its exit code is unreliable [[4]](https://github.com/kirodotdev/Kiro/issues/12111); steersync's own schemas are the gate |
| No new runtime dependency | Use the standard library (`hashlib`, `difflib`, `json`, `xml.etree`) and the existing `steersync.gitlab` HTTP client |

## 3. Requirements (EARS)

Exit codes: existing steersync codes keep their meaning (`3` git, `4` lint, `9` GitLab API).
New codes: `20` scope, layout, junk or secret; `21` behind target or conflicting; `22` gating
duplicate. When several fail, exit with the lowest and report all of them.

**R1 Scope.** WHEN the source branch of a merge request is a steersync proposal branch THE
SYSTEM SHALL require every changed path to sit under that proposal's own
`projects/<project>/` folder (or `global/` for a global proposal) and SHALL exit `20` listing
each offending path.

**R2 Layout allow list.** WHEN a changed or existing file does not match an enabled
collection's central folder and include patterns THE SYSTEM SHALL report it as non Kiro
content and exit `20`. Deny by default.

**R3 Junk.** WHEN a file is a symlink (mode `120000`), a submodule (`160000`), executable
(`100755`) outside an allow listed path, contains a null byte in its first 8,000 bytes,
starts with a known binary signature, or exceeds the size limits THE SYSTEM SHALL exit `20`.

**R4 Secrets.** WHEN a file matches a `lint.forbidden_patterns` entry or `mcp.json` holds a
literal secret THE SYSTEM SHALL exit `20` and SHALL NOT print the matched value.

**R5 Lint and format.** WHEN `steersync lint` finds a finding at or above `lint.fail_level`
in the changed projects THE SYSTEM SHALL exit `4` and print, per file, the diff from
`lint --fix --diff` and the exact command that fixes it.

**R6 Kiro limits.** WHEN a file breaks a documented Kiro hard limit (50,000 characters per
file, 1 MiB, 32 agent resource files, 100,000 resource characters
[[5]](https://kiro.dev/docs/custom-agents/configuration-reference/); `SKILL.md` over 500 lines,
skill description over 1,024 characters [[6]](https://agentskills.io/specification)) THE
SYSTEM SHALL exit `4`.

**R7 Exact duplicates.** WHEN two files in the resulting tree have the same normalised content
(including a project file identical to a `global/` file) THE SYSTEM SHALL exit `22` naming
both files and a suggested action.

**R8 Near duplicates (advisory).** WHEN a changed file is 80 percent or more similar to
another file, or repeats a rule paragraph found elsewhere, THE SYSTEM SHALL report it without
failing.

**R9 Behind target.** WHEN the proposal does not contain the current head of the target
branch, or a trial merge reports conflicts, THE SYSTEM SHALL exit `21` with the message
`Run steersync push again, or comment /rebase on the merge request`.

**R10 Overlap (advisory).** WHEN another open proposal for the same project changes one of
the same files THE SYSTEM SHALL name that merge request and its author and add the overlap
label, without failing.

**R11 Quality score (advisory).** THE SYSTEM SHALL score each changed file from 0 to 100 with
the rubric in section 6 and grade it A to F.

**R12 Reports.** THE SYSTEM SHALL write `summary.json`, `junit.xml` (one test case per check),
`gl-code-quality.json`, `lint.sarif`, `scores.json` and `duplicates.md`, and SHALL keep one
summary note on the merge request up to date (create once, then update in place).

**R13 Post merge.** WHEN a commit lands on the default branch THE SYSTEM SHALL run R2 to R7
over the whole tree, publish `INDEX.json`, `INDEX.md` and `scores.json` as artifacts, and on
failure open or update one issue labelled `kiro-gate-main-red`.

**R14 Housekeeping.** WHEN the schedule runs THE SYSTEM SHALL close an open proposal that a
newer one from the same user and project supersedes, comment on proposals idle for
`stale_days`, close them after `close_after_days`, and report every action taken.

**R15 Safety.** THE SYSTEM SHALL read its configuration from the target branch, never from the
proposal; SHALL reject merge requests from forks; and SHALL never execute submitted content.

**R16 Speed.** The merge request pipeline SHALL finish within two minutes for a proposal of 50
files on a warm cache.

## 4. Design

### 4.1 Package layout (functional style; frozen dataclasses or NamedTuples as records only)

```text
src/steersync/ci/
  __init__.py
  cli.py          # click group "ci": mr, main, housekeeping, report, catalogue, open-issue
  ci_config.py    # load_ci_config(text) -> CiConfig (pydantic, like steersync.config)
  gitio.py        # changed_files(base, head) -> tuple[Change, ...]; is_ancestor(); merge_conflicts(); fetch_mr_heads()
  branch.py       # parse_proposal_branch(config, name) -> Proposal | None
  layout.py       # classify_path(path, collections) -> PathVerdict; check_scope(changes, proposal) -> list[Finding]
  junk.py         # check_modes(changes); sniff_binary(data); check_sizes(changes, limits)
  dupes.py        # normalise(text); exact_groups(files); shingles(text, k); jaccard(a, b); repeated_rules(files)
  overlap.py      # overlapping_paths(mine, others) -> list[Overlap]
  score.py        # score_file(file, findings, rubric) -> FileScore; score_mr(scores) -> MrScore
  report_junit.py, report_codequality.py, report_note.py   # pure renderers
  pipeline.py     # run_mr(ctx), run_main(ctx), run_housekeeping(ctx): compose the pure checks, return Summary
tests/ci/         # pytest; real temporary git repositories; no network
```

Rules for the implementer:

- Every git call goes through `steersync.gitops.run_git`. Every GitLab call goes through
  `steersync.gitlab` (add `upsert_note`, `set_labels`, `close_merge_request`, `create_issue`
  there, with the existing retry policy).
- `branch.parse_proposal_branch` must invert `gitops.build_branch_name` and
  `config.branch.template`. Project slugs contain slashes (`group/app`). Read
  `sync._push_unlocked` to see how a global proposal names its branch, and support both the
  current `{user}-{hash}` form and the planned stable `{user}` form.
- The allow list in `layout.py` is built from the enabled `collections` in the steersync
  configuration (`central_dir`, `include`, `exclude`). Do not duplicate that table.
- Changed files: `git diff --raw --no-renames <base> HEAD`, where `<base>` is
  `CI_MERGE_REQUEST_DIFF_BASE_SHA`. Resolve the target head with
  `git rev-parse origin/<target>`; do not rely on `CI_MERGE_REQUEST_TARGET_BRANCH_SHA`, which
  is only set for merged results pipelines.
- Overlap: list open merge requests once through the API [[7]](https://docs.gitlab.com/api/merge_requests/),
  then fetch `refs/merge-requests/<iid>/head` with git and intersect path sets.
- Duplicates: normalise (strip front matter, LF, collapse whitespace, lower case, drop
  Markdown markers), then SHA 256 for exact matches; word 5 gram shingles with Jaccard for
  near matches; `difflib.SequenceMatcher` for texts under 40 words; paragraph hashes of 8
  words or more for repeated rules. For JSON, hash `json.dumps(obj, sort_keys=True)`.
- Code Quality fingerprint: SHA 256 of check name, path and normalised message, without the
  line number. Severity map: error to `major`, warning to `minor`, note to `info`, secrets to
  `critical`.
- The summary note carries the hidden marker `<!-- steersync-ci:report v1 -->`; find it, then
  update it; list at most 50 findings and link to the artifacts.

### 4.2 Configuration: `steersync-ci.yaml` at the root of the central repository

```yaml
version: 1
limits:
  max_file_bytes: 262144
  max_markdown_chars: 50000
  max_files_per_proposal: 200
  allow_executable: ["projects/**/skills/*/scripts/**", "global/skills/*/scripts/**"]
  allow_binary_ext: [".png", ".svg"]
duplicates:
  exact: gate            # gate | advisory | off
  near_threshold: 0.80
  overlap_threshold: 0.50
  short_text_words: 40
  short_text_ratio: 0.90
  rule_min_words: 8
quality:
  mode: advisory         # advisory | gate
  fail_below_grade: F    # used only when mode is gate
staleness:
  require_up_to_date: true
housekeeping:
  stale_days: 14
  close_after_days: 30
  close_superseded: true
reporting:
  note_marker: "steersync-ci:report v1"
  label_prefix: "kiro-gate"
  max_findings_in_note: 50
```

Export its JSON Schema with `steersync schema export` next to the existing schemas.

### 4.3 Tokens

| Variable | Kind | Role | Protected | Used by |
|---|---|---|---|---|
| `CI_JOB_TOKEN` | built in | read | n/a | clone, list open merge requests, read notes |
| `KIRO_GATE_REPORT_TOKEN` | project access token, `api` | Reporter | no (masked, hidden) | summary note and labels |
| `KIRO_GATE_ADMIN_TOKEN` | project access token, `api` | Developer | yes | housekeeping, issue on a red default branch |

## 5. The pipeline file

Store it in a separate project (for example `platform/kiro-ci-config`) and point the central
repository at it. Also keep a copy as `tests/ci/fixtures/gitlab-ci.yml` with a test that parses
it. Image and cache settings follow the uv guide for GitLab [[8]](https://docs.astral.sh/uv/guides/integration/gitlab/).

```yaml
workflow:
  name: "kiro-gate:$GATE_KIND"
  auto_cancel:
    on_new_commit: interruptible
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event" && $CI_MERGE_REQUEST_TARGET_BRANCH_NAME == $CI_DEFAULT_BRANCH
      variables: { GATE_KIND: "mr" }
    - if: $CI_PIPELINE_SOURCE == "schedule" && $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
      variables: { GATE_KIND: "housekeeping" }
    - if: $CI_PIPELINE_SOURCE == "push" && $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
      variables: { GATE_KIND: "main" }
    - when: never                      # no branch pipelines for proposal branches

variables:
  STEERSYNC_VERSION: "0.13.0"          # pin; change only through a reviewed merge request here
  GIT_DEPTH: "0"                       # small text repository: exact merge base
  UV_CACHE_DIR: "$CI_PROJECT_DIR/.uv-cache"
  UV_LINK_MODE: "copy"
  UV_DEFAULT_INDEX: "$CORPORATE_PYPI_URL"
  UV_PYTHON_DOWNLOADS: "never"
  STEERSYNC: "uvx --from steersync==${STEERSYNC_VERSION} steersync"

default:
  image: "$CORPORATE_REGISTRY/astral-sh/uv:python3.14-trixie-slim"
  interruptible: true
  timeout: 5m
  retry:
    max: 2
    when: [runner_system_failure, stuck_or_timeout_failure, api_failure, scheduler_failure]
    exit_codes: [3, 9]                 # git or GitLab API trouble, never a real finding
  cache:
    - key: "uv-steersync-$STEERSYNC_VERSION"
      paths: [".uv-cache"]

stages: [check, report, publish]

mr:check:
  stage: check
  rules: [{ if: '$GATE_KIND == "mr"' }]
  script:
    - git fetch --quiet origin "$CI_MERGE_REQUEST_TARGET_BRANCH_NAME"
    - $STEERSYNC ci mr
        --base "$CI_MERGE_REQUEST_DIFF_BASE_SHA"
        --target-ref "origin/$CI_MERGE_REQUEST_TARGET_BRANCH_NAME"
        --source-branch "$CI_MERGE_REQUEST_SOURCE_BRANCH_NAME"
        --out reports/
  artifacts:
    when: always
    expire_in: 30 days
    paths: [reports/]
    reports:
      junit: reports/junit.xml
      codequality: reports/gl-code-quality.json

mr:report:
  stage: report
  needs: [{ job: "mr:check", artifacts: true }]
  rules: [{ if: '$GATE_KIND == "mr"', when: always }]
  allow_failure: true                  # a reporting outage must not block merging
  script:
    - $STEERSYNC ci report --summary reports/summary.json --mr "$CI_MERGE_REQUEST_IID"

main:verify:
  stage: check
  resource_group: kiro-default-branch
  interruptible: false
  rules: [{ if: '$GATE_KIND == "main"' }]
  script:
    - $STEERSYNC ci main --out reports/
  artifacts:
    when: always
    expire_in: 90 days
    paths: [reports/]
    reports:
      junit: reports/junit.xml
      codequality: reports/gl-code-quality.json

main:publish:
  stage: publish
  resource_group: kiro-default-branch
  interruptible: false
  needs: ["main:verify"]
  rules: [{ if: '$GATE_KIND == "main"' }]
  script:
    - $STEERSYNC ci catalogue --out public/
  artifacts:
    paths: [public/]

main:on-failure:
  stage: publish
  interruptible: false
  rules: [{ if: '$GATE_KIND == "main"', when: on_failure }]
  script:
    - $STEERSYNC ci open-issue --pipeline "$CI_PIPELINE_URL"

housekeeping:
  stage: check
  resource_group: kiro-default-branch
  interruptible: false
  rules: [{ if: '$GATE_KIND == "housekeeping"' }]
  script:
    - $STEERSYNC ci housekeeping --report reports/housekeeping.md
  artifacts:
    when: always
    paths: [reports/]
```

Project settings for the central repository (document them in `docs/ci-gate.md`; all on Free):
protected default branch with nobody allowed to push; merge method "Merge commit with semi
linear history"; squash required; "Pipelines must succeed" on; "Skipped pipelines are
considered successful" off; "All threads must be resolved" on; delete source branch by
default; CI/CD configuration file set to `.gitlab-ci.yml@platform/kiro-ci-config`; job token
allowlist left empty. GitLab's own Secret Detection template is optional
[[9]](https://docs.gitlab.com/user/application_security/secret_detection/pipeline).

## 6. Quality rubric (0 to 100 per file)

| Signal | Weight | Measure | Status |
|---|---|---|---|
| Schema and front matter valid | 20 | No lint error for the collection profile | Gating through R5 |
| Within Kiro hard limits | 15 | R6 | Gating through R6 |
| Not an exact duplicate | 10 | R7 | Gating through R7 |
| Internal references resolve | 10 | Relative links, `#[[file:]]`, `file://`, `skill://` targets exist | Gating through lint |
| Scoping | 10 | Always included steering under 200 lines; skill description says when to use it | Advisory |
| Specific, imperative language | 10 | Hedge phrases per 100 words; imperative verbs at line start | Advisory |
| Uniqueness | 5 | Near duplicate similarity under 0.80 | Advisory |
| Purpose statement | 5 | First heading followed by a short purpose paragraph | Advisory |
| Concrete examples | 5 | At least one fenced code block or Example section | Advisory |
| Readability | 5 | Mean sentence length of 25 words or fewer | Advisory |
| Ownership and freshness | 5 | `owner` and `review-by` metadata present and not past | Advisory |

Grades: A from 90, B from 80, C from 70, D from 60, F below 60. The merge request score is the
lowest and the mean of its changed files. Weights and word lists live in configuration.

## 7. Tasks (each ends with its verification command)

Write the failing test first, then the code. Acceptance criteria follow the EARS form
[[10]](https://kiro.dev/docs/specs/feature-specs/).

| # | Task | Depends on | Verify |
|---|---|---|---|
| 1 | `ci_config.py`, schema export, example file | none | `uv run pytest tests/ci/test_ci_config.py -q` |
| 2 | `gitio.py`: changed files with modes, ancestor check, trial merge, fetch of merge request heads | none | `uv run pytest tests/ci/test_gitio.py -q` |
| 3 | `branch.py`: parse both branch forms, slugs with slashes, global proposals | 1 | `uv run pytest tests/ci/test_branch.py -q` |
| 4 | `layout.py` and `junk.py` (R1 to R4) | 1, 2, 3 | `uv run pytest tests/ci/test_layout.py tests/ci/test_junk.py -q` |
| 5 | `dupes.py` (R7, R8) with hypothesis tests for `normalise` | 1 | `uv run pytest tests/ci/test_dupes.py -q` |
| 6 | `score.py` (R11) | 1 | `uv run pytest tests/ci/test_score.py -q` |
| 7 | Renderers: JUnit, Code Quality, note (R12) | none | `uv run pytest tests/ci/test_reports.py -q` |
| 8 | `pipeline.run_mr` and `steersync ci mr` (R5, R6, R9, R15) | 2 to 7 | `uv run pytest tests/ci/test_mr.py -q` |
| 9 | `steersync.gitlab` additions, `overlap.py`, `steersync ci report` (R10, R12) | 7, 8 | `uv run pytest tests/ci/test_report.py tests/test_gitlab.py -q` |
| 10 | `pipeline.run_main`, `ci main`, `ci catalogue`, `ci open-issue` (R13) | 8 | `uv run pytest tests/ci/test_main.py -q` |
| 11 | `pipeline.run_housekeeping`, `ci housekeeping` (R14) | 9 | `uv run pytest tests/ci/test_housekeeping.py -q` |
| 12 | Pipeline fixture, `docs/ci-gate.md`, CHANGELOG, timing test for R16 | 8 to 11 | `uv run pytest tests/ci -q && uv run ruff check . && uv run mypy` |

Phases: tasks 1 to 8 (the gate), then 9 and 10 (reports and post merge), then 11 and 12.

Tests that must exist: a proposal touching another project's folder exits `20`; a `.DS_Store`,
a symlink, an executable and a PNG outside the allow list each exit `20`; a secret is reported
without its value; a CRLF file exits `4` and prints the fix command; a project file identical
to a `global/` file exits `22`; a proposal behind the target exits `21`; two proposals changing
one file produce an overlap warning and exit `0`; the note is created once and updated on the
second run; a fork merge request is rejected; configuration changes inside a proposal are
ignored.

```bash
# 1. Create a branch for the work. Next: step 2.
git switch -c feat/ci-gate

# 2. Install the development environment (Python 3.14, all groups). Next: step 3.
uv sync --all-extras

# 3. Start Kiro CLI in the repository and hand it this brief. Next: review the generated spec.
kiro-cli chat
```

## 8. Out of scope

A webhook receiver or bot service; a merge queue; automatic reverts; commits from CI;
contradiction detection by heuristics; an LLM review step; a `pre-commit` based runner; a
published CI/CD component (later, once a second central repository exists).

## References

[[1]](https://kiro.dev/docs/specs/) Kiro specs\
[[2]](https://docs.gitlab.com/ci/pipelines/merged_results_pipelines/) GitLab merged results pipelines\
[[3]](https://docs.gitlab.com/ci/jobs/fine_grained_permissions/) GitLab job token permissions\
[[4]](https://github.com/kirodotdev/Kiro/issues/12111) Kiro issue 12111, agent validate exit code\
[[5]](https://kiro.dev/docs/custom-agents/configuration-reference/) Kiro agent configuration reference\
[[6]](https://agentskills.io/specification) Agent Skills specification\
[[7]](https://docs.gitlab.com/api/merge_requests/) GitLab merge requests API\
[[8]](https://docs.astral.sh/uv/guides/integration/gitlab/) uv with GitLab CI\
[[9]](https://docs.gitlab.com/user/application_security/secret_detection/pipeline) GitLab pipeline secret detection\
[[10]](https://kiro.dev/docs/specs/feature-specs/) Kiro feature specs and EARS
