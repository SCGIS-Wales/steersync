"""Compose the pure CI gate checks into one merge request run (``steersync ci mr``).

Safety (R15): the gate's configuration is read from the target branch's tree, never from
the proposal or the work tree (:func:`load_target_ci_config`); merge requests from forks
are rejected before anything of theirs is read; submitted content is only ever read as
blobs, and the lint step writes plain files to a scratch directory. No hook, script or
filter of the proposal runs.
"""

import os
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path
from typing import NamedTuple

from steersync import gitlab
from steersync.ci import gitio, housekeeping
from steersync.ci.branch import parse_proposal_branch
from steersync.ci.ci_config import CI_CONFIG_FILE, CiConfig, DuplicatesConfig, load_ci_config
from steersync.ci.dupes import (
    duplicate_findings,
    exact_groups,
    exact_message,
    near_pairs,
    normalise,
)
from steersync.ci.housekeeping import HousekeepingContext, HousekeepingResult
from steersync.ci.junk import (
    MARKDOWN_SUFFIXES,
    check_content,
    check_count,
    check_modes,
    check_secrets,
    sniff_binary,
)
from steersync.ci.kiro_limits import kiro_limit_findings
from steersync.ci.layout import check_layout, check_scope, classify_path
from steersync.ci.lintgate import LintOutcome, lint_changed, place_of
from steersync.ci.model import (
    EXIT_BEHIND,
    EXIT_DUPLICATE,
    EXIT_LINT,
    EXIT_SCOPE,
    Change,
    FileScore,
    Finding,
    Proposal,
    Summary,
    exit_code_of,
)
from steersync.ci.overlap import find_overlaps
from steersync.ci.score import Rubric, score_file
from steersync.config import Config
from steersync.errors import ConfigError, GitLabError
from steersync.fixes.model import FileFix
from steersync.lint import LintReport

REGULAR_MODES = frozenset({"100644", "100755"})
GRADES = "ABCDF"
REBASE_HINT = "Run steersync push again, or comment /rebase on the merge request"

# Every check id the merge request gate runs, in report order.
BASE_CHECKS: tuple[str, ...] = (
    "fork",
    "scope",
    "junk-count",
    "junk-symlink",
    "junk-submodule",
    "junk-executable",
    "layout",
    "junk-file",
    "junk-binary",
    "junk-size",
    "secret",
    "lint",
    "kiro-limit",
)


class MrContext(NamedTuple):
    """Everything ``run_mr`` needs; ``ci_config`` comes from the target branch (R15)."""

    config: Config
    repo: Path
    base: str  # CI_MERGE_REQUEST_DIFF_BASE_SHA
    target_ref: str  # origin/<target branch>
    source_branch: str
    head: str = "HEAD"
    env: Mapping[str, str] | None = None  # git environment and CI variables
    today: date | None = None  # None means today (UTC)
    ci_config: CiConfig = CiConfig()


class MrResult(NamedTuple):
    """A run's summary plus what only the reports need."""

    summary: Summary
    lint: LintReport  # every lint finding, central paths (lint.sarif)
    fixes: tuple[FileFix, ...] = ()  # pending formatting fixes (lint --fix --diff)


def load_target_ci_config(
    config: Config, repo: Path, target_ref: str, env: Mapping[str, str] | None = None
) -> CiConfig:
    """``steersync-ci.yaml`` from the tree of ``target_ref``; defaults when it has none."""
    entry = gitio.read_tree(config, repo, target_ref, env).get(CI_CONFIG_FILE)
    if entry is None or entry[0] not in REGULAR_MODES:
        return load_ci_config(None)
    data = gitio.blob_bytes(config, repo, entry[1], env)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = f"{CI_CONFIG_FILE} on {target_ref} is not UTF-8 text"
        raise ConfigError(msg) from exc
    return load_ci_config(text)


def fork_findings(env: Mapping[str, str]) -> list[Finding]:
    """R15: a merge request whose source project is not this project comes from a fork."""
    source = env.get("CI_MERGE_REQUEST_SOURCE_PROJECT_ID", "").strip()
    project = env.get("CI_PROJECT_ID", "").strip()
    if not source or source == project:
        return []
    return [
        Finding(
            "fork",
            None,
            "error",
            "merge requests from forks are not checked or accepted; push the proposal to "
            "this repository with steersync push",
            EXIT_SCOPE,
        )
    ]


def _staleness(ctx: MrContext, target: str, head: str) -> tuple[list[str], list[Finding]]:
    """R9: behind the target (when required) and trial merge conflicts."""
    config, repo, env = ctx.config, ctx.repo, ctx.env
    checks: list[str] = []
    findings: list[Finding] = []
    if ctx.ci_config.staleness.require_up_to_date:
        checks.append("behind-target")
        if not gitio.is_ancestor(config, repo, target, head, env):
            findings.append(
                Finding(
                    "behind-target",
                    None,
                    "error",
                    f"the proposal does not contain the head of {ctx.target_ref} "
                    f"({target[:12]}). {REBASE_HINT}",
                    EXIT_BEHIND,
                )
            )
    checks.append("merge-conflict")
    findings.extend(
        Finding(
            "merge-conflict",
            path,
            "error",
            f"{path} conflicts with {ctx.target_ref}. {REBASE_HINT}",
            EXIT_BEHIND,
        )
        for path in gitio.merge_conflicts(config, repo, target, head, env)
    )
    return checks, findings


def _best_near(pairs: Sequence[tuple[str, str, float]]) -> dict[str, float]:
    best: dict[str, float] = {}
    for a, b, score in pairs:
        for path in (a, b):
            best[path] = max(best.get(path, 0.0), score)
    return best


class _Gate(NamedTuple):
    """What the shared content checks read: the settings and the scoring date."""

    config: Config
    ci_config: CiConfig
    today: date | None


def _scores(
    gate: _Gate,
    texts: Mapping[str, bytes],
    all_files: Mapping[str, bytes],
    findings: Sequence[Finding],
    lint: LintReport,
    best: Mapping[str, float] | None = None,
) -> list[FileScore]:
    """R11: score every Markdown file of ``texts`` (collection files).

    ``best`` is each file's highest near-duplicate similarity, computed here when None.
    """
    quality, dupes = gate.ci_config.quality, gate.ci_config.duplicates
    rubric = Rubric(
        weights=quality.weights,
        hedge_phrases=quality.hedge_phrases,
        always_max_lines=quality.always_max_lines,
        sentence_max_words=quality.sentence_max_words,
    )
    markdown = {p: d for p, d in texts.items() if Path(p).suffix.lower() in MARKDOWN_SUFFIXES}
    if not markdown:
        return []
    if best is None:
        best = _best_near(
            near_pairs(
                markdown,
                all_files,
                threshold=dupes.near_threshold,
                short_text_words=dupes.short_text_words,
                short_text_ratio=dupes.short_text_ratio,
            )
        )
    # Unresolved references are lint errors; the rubric scores them as their own signal.
    references = [
        Finding("reference", f.path, "error", f.message)
        for f in lint.findings
        if f.rule.startswith("ref-") and f.severity == "error"
    ]
    today = gate.today or datetime.now(UTC).date()
    scores: list[FileScore] = []
    for path, data in sorted(markdown.items()):
        verdict = classify_path(path, gate.config)
        kind = gate.config.collections[verdict.collection].lint if verdict.collection else ""
        scores.append(
            score_file(
                path,
                data.decode("utf-8", errors="replace"),
                [*findings, *references],
                rubric,
                kind=kind,
                inclusion=None,
                near_similarity=best.get(path, 0.0),
                today=today,
            )
        )
    return scores


def _quality_findings(ci_config: CiConfig, scores: Sequence[FileScore]) -> list[Finding]:
    quality = ci_config.quality
    if quality.mode != "gate":
        return []
    threshold = GRADES.index(quality.fail_below_grade)
    return [
        Finding(
            "quality",
            s.path,
            "error",
            f"{s.path} scores {s.score} (grade {s.grade}), at or below the gate grade "
            f"{quality.fail_below_grade}",
            EXIT_LINT,
        )
        for s in scores
        if GRADES.index(s.grade) >= threshold
    ]


def _collection_file(path: str, config: Config) -> bool:
    verdict = classify_path(path, config)
    return verdict.allowed and verdict.collection is not None


def _duplicate_checks(ci_config: CiConfig) -> list[str]:
    exact = [] if ci_config.duplicates.exact == "off" else ["duplicate-exact"]
    return [*exact, "duplicate-near", "duplicate-rule"]


class TreeFiles(NamedTuple):
    """The files of one tree the checks read, each blob read once."""

    entries: dict[str, tuple[str, str]]  # every entry: path -> (mode, object id)
    contents: dict[str, bytes]  # object id -> bytes, for every blob read
    collection: dict[str, str]  # regular collection files: path -> object id
    texts: dict[str, bytes]  # the collection files that are not binary: path -> bytes


def read_tree_files(
    config: Config,
    repo: Path,
    ref: str,
    env: Mapping[str, str] | None = None,
    *,
    extra_blobs: Sequence[str] = (),
) -> TreeFiles:
    """Every collection file of ``ref``'s tree, plus the blobs in ``extra_blobs``."""
    entries = gitio.read_tree(config, repo, ref, env)
    collection = {
        path: oid
        for path, (mode, oid) in entries.items()
        if mode in REGULAR_MODES and _collection_file(path, config)
    }
    contents = gitio.blobs_bytes(config, repo, [*extra_blobs, *collection.values()], env)
    texts = {
        path: contents[oid]
        for path, oid in collection.items()
        if sniff_binary(contents[oid]) is None
    }
    return TreeFiles(entries, contents, collection, texts)


def _content_findings(
    gate: _Gate, blobs: Mapping[str, str], contents: Mapping[str, bytes]
) -> list[Finding]:
    """R3 content and R4 secrets of each ``path -> object id`` in ``blobs``."""
    findings: list[Finding] = []
    for path, oid in blobs.items():
        findings.extend(check_content(path, contents[oid], gate.ci_config.limits))
        findings.extend(check_secrets(path, contents[oid], gate.config))
    return findings


class _TextRun(NamedTuple):
    findings: list[Finding]
    scores: list[FileScore]
    lint: LintOutcome


def _text_checks(
    gate: _Gate,
    texts: Mapping[str, bytes],
    files: TreeFiles,
    earlier: Sequence[Finding],
    *,
    whole_tree: bool = False,
) -> _TextRun:
    """R5 lint, R6 limits, R7 and R8 duplicates and R11 scores of the text files ``texts``.

    ``earlier`` are the findings so far (they feed the scores); the result holds only the
    findings of these checks. ``whole_tree`` (the default branch run) lints the scopes in
    parallel and compares every file with every other once (:func:`_tree_duplicates`).
    """
    config, dupes = gate.config, gate.ci_config.duplicates
    findings: list[Finding] = []
    for path, data in texts.items():
        findings.extend(kiro_limit_findings(path, data, config.lint))
    tree = {p: files.contents[oid] for p, oid in files.collection.items()}
    if whole_tree:
        outcome = _lint_by_scope(config, texts, tree)
        duplicates, best = _tree_duplicates(texts, dupes, config.remote.global_dir)
        findings.extend(outcome.findings)
        findings.extend(duplicates)
        scores = _scores(gate, texts, texts, [*earlier, *findings], outcome.report, best)
        findings.extend(_quality_findings(gate.ci_config, scores))
        return _TextRun(findings, scores, outcome)
    outcome = lint_changed(config, texts, tree)
    findings.extend(outcome.findings)
    findings.extend(
        duplicate_findings(
            texts,
            files.texts,
            mode=dupes.exact,
            near_threshold=dupes.near_threshold,
            short_text_words=dupes.short_text_words,
            short_text_ratio=dupes.short_text_ratio,
            rule_min_words=dupes.rule_min_words,
            global_dir=config.remote.global_dir,
        )
    )
    scores = _scores(gate, texts, files.texts, [*earlier, *findings], outcome.report)
    findings.extend(_quality_findings(gate.ci_config, scores))
    return _TextRun(findings, scores, outcome)


def _overlap(
    ctx: MrContext, proposal: Proposal | None, paths: Sequence[str]
) -> tuple[list[str], list[Finding]]:
    """R10 (advisory): runs in a merge request pipeline with a job token, else not at all."""
    env = os.environ if ctx.env is None else ctx.env
    iid = env.get("CI_MERGE_REQUEST_IID", "").strip()
    if proposal is None or not iid.isdigit() or not env.get(gitlab.JOB_TOKEN_ENV, "").strip():
        return [], []
    try:
        client = gitlab.client_from_ci_env(env, config=ctx.config)
    except GitLabError as exc:
        return ["overlap"], [Finding("overlap", None, "note", f"overlap check skipped: {exc}")]
    findings = find_overlaps(
        ctx.config,
        ctx.repo,
        client=client,
        my_iid=int(iid),
        target_ref=ctx.target_ref,
        my_paths=paths,
        project=proposal.project,
        env=env,
    )
    return ["overlap"], findings


def evaluate_mr(ctx: MrContext) -> MrResult:
    """Run every merge request check; the summary plus the lint report and fixes."""
    config, repo, env, ci = ctx.config, ctx.repo, ctx.env, ctx.ci_config
    rejected = fork_findings(os.environ if env is None else env)
    if rejected:
        summary = Summary("mr", exit_code_of(rejected), tuple(rejected), ("fork",))
        return MrResult(summary, LintReport((), 0))
    head = gitio.resolve(config, repo, ctx.head, env)
    target = gitio.resolve(config, repo, ctx.target_ref, env)
    changes = gitio.changed_files(config, repo, ctx.base, head, env)
    proposal = parse_proposal_branch(config, ctx.source_branch)
    present = [c for c in changes if c.status != "D"]
    gate = _Gate(config, ci, ctx.today)

    findings: list[Finding] = [
        *check_scope(changes, proposal, config),
        *check_count(changes, ci.limits.max_files_per_proposal),
        *check_modes(changes, ci.limits.allow_executable),
        *check_layout([c.path for c in present], config),
    ]
    # Content: the changed regular files and every collection file of the resulting tree.
    changed_blobs = {c.path: c.new_blob for c in present if c.new_mode in REGULAR_MODES}
    files = read_tree_files(config, repo, head, env, extra_blobs=list(changed_blobs.values()))
    findings.extend(_content_findings(gate, changed_blobs, files.contents))
    texts = {path: files.texts[path] for path in changed_blobs if path in files.texts}
    stale_checks, stale = _staleness(ctx, target, head)
    run = _text_checks(gate, texts, files, [*findings, *stale])
    # Report order: lint and limits, staleness, then duplicates and quality.
    findings.extend(f for f in run.findings if f.check in {"kiro-limit", "lint"})
    findings.extend(stale)
    findings.extend(f for f in run.findings if f.check not in {"kiro-limit", "lint"})
    overlap_checks, overlaps = _overlap(ctx, proposal, [c.path for c in changes])
    findings.extend(overlaps)

    checks = [*BASE_CHECKS, *stale_checks, *_duplicate_checks(ci), "quality", *overlap_checks]
    summary = Summary(
        kind="mr",
        exit_code=exit_code_of(findings),
        findings=tuple(findings),
        checks_run=tuple(dict.fromkeys(checks)),
        scores=tuple(run.scores),
        proposal=proposal,
        changed=tuple(c.path for c in changes),
    )
    return MrResult(summary, run.lint.report, run.lint.fixes)


def run_mr(ctx: MrContext) -> Summary:
    """Gate one merge request: every finding and the exit code (lowest gating code)."""
    return evaluate_mr(ctx).summary


# --------------------------------------------------------------- the default branch (R13)

MAX_LINT_PROCESSES = 8
# Jaccard of the word sets above which two short texts are compared character by character.
SHORT_WORD_OVERLAP = 0.5

# Every check id the default branch run makes, in report order (duplicates and quality
# follow, as configured).
MAIN_CHECKS: tuple[str, ...] = (
    "junk-symlink",
    "junk-submodule",
    "junk-executable",
    "layout",
    "junk-file",
    "junk-binary",
    "junk-size",
    "secret",
    "lint",
    "kiro-limit",
)


class MainContext(NamedTuple):
    """Everything ``run_main`` needs.

    ``ci_config`` None reads ``steersync-ci.yaml`` from the tree of ``ref``: on the default
    branch the commit under test is the target (R15).
    """

    config: Config
    repo: Path
    ref: str = "HEAD"
    env: Mapping[str, str] | None = None
    today: date | None = None  # None means today (UTC)
    ci_config: CiConfig | None = None


class MainScan(NamedTuple):
    """A default branch run, with the commit and the files it read (for the catalogue)."""

    result: MrResult
    commit: str
    files: TreeFiles
    ci_config: CiConfig


def _as_change(path: str, mode: str, oid: str) -> Change:
    """A tree entry as if the whole tree were added, for the mode checks."""
    return Change(path, "A", "000000", mode, oid)


def scan_main(ctx: MainContext) -> MainScan:
    """R2 to R7 (and the advisory R8 and R11) over the whole tree of ``ctx.ref``."""
    config, repo, env = ctx.config, ctx.repo, ctx.env
    commit = gitio.resolve(config, repo, ctx.ref, env)
    ci = ctx.ci_config or load_target_ci_config(config, repo, commit, env)
    gate = _Gate(config, ci, ctx.today)
    entries = gitio.read_tree(config, repo, commit, env)
    regular = {path: oid for path, (mode, oid) in entries.items() if mode in REGULAR_MODES}
    findings: list[Finding] = [
        *check_modes(
            [_as_change(path, mode, oid) for path, (mode, oid) in entries.items()],
            ci.limits.allow_executable,
        ),
        *check_layout(list(entries), config),
    ]
    files = read_tree_files(config, repo, commit, env, extra_blobs=list(regular.values()))
    findings.extend(_content_findings(gate, regular, files.contents))
    run = _text_checks(gate, files.texts, files, findings, whole_tree=True)
    findings.extend(run.findings)
    exact = [] if ci.duplicates.exact == "off" else ["duplicate-exact"]
    checks = [*MAIN_CHECKS, *exact, "duplicate-near", "quality"]
    summary = Summary(
        kind="main",
        exit_code=exit_code_of(findings),
        findings=tuple(findings),
        checks_run=tuple(dict.fromkeys(checks)),
        scores=tuple(run.scores),
    )
    return MainScan(MrResult(summary, run.lint.report, run.lint.fixes), commit, files, ci)


def evaluate_main(ctx: MainContext) -> MrResult:
    """The default branch run: the summary plus the lint report and pending fixes."""
    return scan_main(ctx).result


def run_main(ctx: MainContext) -> Summary:
    """Gate the default branch: every finding over the whole tree and the exit code."""
    return evaluate_main(ctx).summary


def _lint_by_scope(
    config: Config, texts: Mapping[str, bytes], tree: Mapping[str, bytes]
) -> LintOutcome:
    """:func:`lint_changed` over every file, one scope (global or a project) per process.

    Linting and fix planning cost tens of milliseconds a file, so a tree of thousands of
    files is spread over the processors. Each scope is linted against its own files only,
    exactly as ``lint_changed`` does it in one process; outcomes are merged in scope order.
    """
    scopes: dict[tuple[str, str], dict[str, bytes]] = {}
    for path in texts:
        place = place_of(path, config)
        if place is not None:
            scopes.setdefault((place.scope[0], place.scope[1] or ""), {})[path] = texts[path]
    work: list[tuple[dict[str, bytes], dict[str, bytes]]] = []
    for key in sorted(scopes):
        mine = scopes[key]
        scope_tree = {
            p: d
            for p, d in tree.items()
            if (place := place_of(p, config)) is not None
            and (place.scope[0], place.scope[1] or "") == key
        }
        work.append((mine, scope_tree))
    workers = min(len(work), os.cpu_count() or 1, MAX_LINT_PROCESSES)
    if workers <= 1:
        outcomes = [lint_changed(config, mine, scope_tree) for mine, scope_tree in work]
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(lint_changed, config, m, t) for m, t in work]
            outcomes = [future.result() for future in futures]
    return LintOutcome(
        LintReport(
            tuple(f for o in outcomes for f in o.report.findings),
            sum(o.report.checked for o in outcomes),
        ),
        tuple(fix for o in outcomes for fix in o.fixes),
        tuple(f for o in outcomes for f in o.findings),
    )


Pair = tuple[str, str, float]


def _tree_near_pairs(texts: Mapping[str, bytes], dupes: DuplicatesConfig) -> list[Pair]:
    """Every near-duplicate pair of the tree, each once, in sub-quadratic time.

    Long texts go through :func:`near_pairs` as they are (its shingle index is linear).
    Short texts would need a ``SequenceMatcher`` for every pair, so each is compared only
    with the short texts sharing at least half of their words (texts 90 percent alike
    character for character practically always do), through an inverted word index.
    """
    tokens = {p: normalise(d.decode("utf-8", errors="replace")).split() for p, d in texts.items()}
    words = {p: frozenset(t) for p, t in tokens.items()}
    sizes = {p: len(t) for p, t in tokens.items()}
    short = sorted(p for p in texts if sizes[p] < dupes.short_text_words)
    long_texts = {p: texts[p] for p in texts if sizes[p] >= dupes.short_text_words}

    def near(changed: Mapping[str, bytes], others: Mapping[str, bytes]) -> set[Pair]:
        return set(
            near_pairs(
                changed,
                others,
                threshold=dupes.near_threshold,
                short_text_words=dupes.short_text_words,
                short_text_ratio=dupes.short_text_ratio,
            )
        )

    pairs = near(long_texts, long_texts)
    index: dict[str, list[str]] = {}
    for path in short:
        for word in words[path]:
            index.setdefault(word, []).append(path)
    for a in short:
        shared: dict[str, int] = {}
        for word in words[a]:
            for b in index[word]:
                if b > a:
                    shared[b] = shared.get(b, 0) + 1
        candidates = {
            b: texts[b]
            for b, count in shared.items()
            if count / (len(words[a]) + len(words[b]) - count) >= SHORT_WORD_OVERLAP
        }
        if candidates:
            pairs.update(near({a: texts[a]}, candidates))
    return sorted(pairs)


def _tree_duplicates(
    texts: Mapping[str, bytes], dupes: DuplicatesConfig, global_dir: str
) -> tuple[list[Finding], dict[str, float]]:
    """R7 exact duplicates (one finding per group) and R8 near duplicates of a whole tree.

    The exact finding names the copy to remove: the first one outside ``global_dir``.
    Repeated rule paragraphs (R8 notes) are a merge request aid and not reported here.
    Also returns each file's best near-duplicate similarity, for the scores.
    """
    findings: list[Finding] = []
    if dupes.exact != "off":
        gate = dupes.exact == "gate"
        prefix = global_dir.rstrip("/") + "/"
        for group in exact_groups(texts):
            local = [p for p in group if not p.startswith(prefix)]
            findings.append(
                Finding(
                    check="duplicate-exact",
                    path=(local or list(group))[0],
                    level="error" if gate else "warning",
                    message=exact_message(group, global_dir),
                    exit_code=EXIT_DUPLICATE if gate else 0,
                )
            )
    pairs = _tree_near_pairs(texts, dupes)
    findings.extend(
        Finding(
            check="duplicate-near",
            path=a,
            level="warning",
            message=f"{a} is {score:.0%} similar to {b}; merge them or keep one",
        )
        for a, b, score in pairs
    )
    return findings, _best_near(pairs)


def run_housekeeping(ctx: HousekeepingContext) -> HousekeepingResult:
    """R14: close superseded proposals, warn idle ones and close those still idle."""
    return housekeeping.run_housekeeping(ctx)
