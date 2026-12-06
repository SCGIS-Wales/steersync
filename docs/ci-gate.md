# The CI gate for the central Kiro repository

The `steersync ci` commands quality check every Kiro file submitted to the central
repository, in one GitLab pipeline. The same checks run on a laptop and in CI, and the
pipeline needs nothing but GitLab Free: no webhook receiver, no extra service, and CI never
commits.

| Pipeline | When | Jobs |
|---|---|---|
| Merge request | A proposal targets the default branch | `mr:check` gates the proposal; `mr:report` keeps one summary note and the labels up to date |
| Default branch | A commit lands on the default branch | `main:verify` rechecks the whole tree; `main:publish` publishes the catalogue; `main:on-failure` opens one issue |
| Housekeeping | A pipeline schedule on the default branch | `housekeeping` closes superseded and stale proposals |

## What the gate checks

| Check | Gates? | Exit code |
|---|---|---|
| Fork merge requests are refused | yes | 20 |
| Scope: a proposal changes only its own project folder (or `global/` for a global proposal) | yes | 20 |
| Layout: every file belongs to a collection | yes | 20 |
| Junk: symlinks, submodules, executables and binaries outside the allow lists, files over `limits.max_file_bytes`, `.DS_Store` and friends | yes | 20 |
| Secrets (reported without their value) | yes | 20 |
| Behind the target branch (with `staleness.require_up_to_date`), or a trial merge conflicts | yes | 21 |
| Exact duplicate of another file | with `duplicates.exact: gate` | 22 |
| Lint and format (`steersync lint` with the collection profile); the fix is printed as `fixes.diff`, never committed | yes | 4 |
| Kiro limits (for example 50,000 characters of Markdown) | yes | 4 |
| Near duplicates and shared sections | advisory | |
| Other open proposals that change the same files | advisory | |
| Quality score, A to F | advisory, or gating with `quality.mode: gate` | 4 |

When several checks fail the gate exits with the lowest code and reports all of them. Exit 3
(git) and 9 (GitLab API) mean trouble, not a finding, and are the only codes the pipeline
retries.

Every merge request run writes `summary.json`, `junit.xml` (one test case per check),
`gl-code-quality.json` (shown in the merge request widget), `lint.sarif`, `scores.json`,
`duplicates.md` and `fixes.diff` to `reports/`.

## Configuration: `steersync-ci.yaml`

Put `steersync-ci.yaml` at the root of the central repository. The gate reads it from the
target branch, never from the proposal, so a merge request cannot weaken its own gate.
Every key is optional; the
[example file](https://github.com/SCGIS-Wales/steersync/blob/main/src/steersync/resources/steersync-ci.example.yaml)
lists them all with their defaults, and `steersync schema export --kind ci` writes the JSON
Schema for editors.

The housekeeping keys:

```yaml
housekeeping:
  stale_days: 14          # warn a proposal idle this long
  close_after_days: 30    # close it when still idle this long
  close_superseded: true  # close older proposals of the same user and project
```

## Setting up GitLab

All of this works on GitLab Free.

1. **Create a separate, locked project for the pipeline file**, for example
   `platform/kiro-ci-config`, and add the file below as `.gitlab-ci.yml`. Only the people
   who own the gate may push to it.
2. **Point the central repository at it:** Settings, CI/CD, General pipelines, "CI/CD
   configuration file": `.gitlab-ci.yml@platform/kiro-ci-config`.
3. **Merge request settings of the central repository:**
   - Merge method "Merge commit with semi-linear history" (GitLab Free has no merged
     results pipelines or merge trains, so the gate checks that a proposal is up to date).
   - Squash commits when merging: required.
   - "Pipelines must succeed": on. "Skipped pipelines are considered successful": off.
   - "All threads must be resolved": on.
   - "Enable 'Delete source branch' option by default": on.
4. **Protect the default branch** with nobody allowed to push; changes arrive only through
   merge requests.
5. **Leave the job token allowlist empty** (Settings, CI/CD, Job token permissions).
6. **Create the two project access tokens** below and add them as CI/CD variables.
7. **Create a pipeline schedule** on the default branch (Build, Pipeline schedules), for
   example daily at 06:00, for housekeeping.
8. Optionally, include GitLab's own Secret Detection template as well.

### Tokens

| Variable | Kind | Role | Variable settings | Used by |
|---|---|---|---|---|
| `CI_JOB_TOKEN` | built in | | | Clone, list open merge requests, read notes |
| `KIRO_GATE_REPORT_TOKEN` | Project access token, `api` scope | Reporter | Masked and hidden; not protected, as merge request pipelines run on unprotected branches | `ci report`: the summary note and labels |
| `KIRO_GATE_ADMIN_TOKEN` | Project access token, `api` scope | Developer | Masked, hidden and protected | `ci housekeeping`, `ci open-issue` |

The job token cannot write notes or labels, so the two writes use project access tokens with
the least role that works. Tokens are read from the environment and never printed or
written to a report. If the job token may not list merge requests, the overlap check says
"skipped" instead of failing.

### Labels

| Label | Meaning |
|---|---|
| `kiro-gate::passed`, `kiro-gate::failed` | The last gate result of a merge request |
| `kiro-gate::overlap` | Another open proposal for the same project changes the same files |
| `kiro-gate::stale` | Housekeeping warned that the proposal is idle |
| `kiro-gate-main-red` | The issue that says the default branch is red |

The prefix is `reporting.label_prefix`.

## Housekeeping

`steersync ci housekeeping` runs from the schedule and acts only on proposal branches of
the central project itself (other branches and merge requests from forks are left alone):

- **Superseded.** Of the open proposals of one user for one project (or for the global
  scope), only the newest stays open; the others are closed with a note naming it.
- **Stale.** A proposal with no activity for `stale_days` gets one note and the
  `kiro-gate::stale` label.
- **Closed.** A labelled proposal still idle after `close_after_days` is closed, but only
  once its warning is at least `close_after_days - stale_days` days old, so nobody is closed
  without notice.
- **Active again.** A push or a comment on a labelled proposal removes the label.

Every action is listed in `reports/housekeeping.md`. A failed action is reported and the
others go on; the job then exits 9. Try it first with `--dry-run`, which changes nothing.

## Running the checks on a laptop

```bash
git fetch origin main
steersync ci mr --base "$(git merge-base origin/main HEAD)" --target-ref origin/main \
  --source-branch "$(git branch --show-current)" --out reports/
```

`steersync ci main --out reports/` checks the whole tree, and `steersync ci catalogue --out
public/` writes the catalogue.

## The pipeline file

Pin `STEERSYNC_VERSION` and change it only through a reviewed merge request in the pipeline
project. `CORPORATE_PYPI_URL` and `CORPORATE_REGISTRY` are CI/CD variables for your package
index and image registry.

```yaml
# The Kiro gate pipeline (docs/ci-gate.md). Keep it in a separate, locked project, for
# example platform/kiro-ci-config, and set the central repository's "CI/CD configuration
# file" to .gitlab-ci.yml@platform/kiro-ci-config, so a proposal can never weaken its gate.
# tests/ci/test_pipeline_file.py checks every steersync command and option used here.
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
  STEERSYNC_VERSION: "0.17.0"          # pin; change only through a reviewed merge request here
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

See [Commands](commands.md) for every `ci` option and [the build brief](plans/kiro-ci-gate-build.md)
for the requirements behind each check.
