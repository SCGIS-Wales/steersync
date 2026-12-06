"""Compose the pure CI gate checks into one merge request run (``steersync ci mr``).

Safety (R15): the gate's configuration is read from the target branch's tree, never from
the proposal or the work tree (:func:`load_target_ci_config`); merge requests from forks
are rejected before anything of theirs is read; submitted content is only ever read as
blobs, and the lint step writes plain files to a scratch directory. No hook, script or
filter of the proposal runs.
"""

import os
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import NamedTuple

from steersync.ci import gitio
from steersync.ci.branch import parse_proposal_branch
from steersync.ci.ci_config import CI_CONFIG_FILE, CiConfig, load_ci_config
from steersync.ci.dupes import duplicate_findings, near_pairs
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
from steersync.ci.lintgate import LintOutcome, lint_changed
from steersync.ci.model import (
    EXIT_BEHIND,
    EXIT_LINT,
    EXIT_SCOPE,
    FileScore,
    Finding,
    Summary,
    exit_code_of,
)
from steersync.ci.score import Rubric, score_file
from steersync.config import Config
from steersync.errors import ConfigError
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


def _scores(
    ctx: MrContext,
    texts: Mapping[str, bytes],
    all_files: Mapping[str, bytes],
    findings: Sequence[Finding],
    lint: LintReport,
) -> list[FileScore]:
    """R11: score every changed Markdown file of a collection."""
    quality, dupes = ctx.ci_config.quality, ctx.ci_config.duplicates
    rubric = Rubric(
        weights=quality.weights,
        hedge_phrases=quality.hedge_phrases,
        always_max_lines=quality.always_max_lines,
        sentence_max_words=quality.sentence_max_words,
    )
    markdown = {p: d for p, d in texts.items() if Path(p).suffix.lower() in MARKDOWN_SUFFIXES}
    if not markdown:
        return []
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
    today = ctx.today or datetime.now(UTC).date()
    scores: list[FileScore] = []
    for path, data in sorted(markdown.items()):
        verdict = classify_path(path, ctx.config)
        kind = ctx.config.collections[verdict.collection].lint if verdict.collection else ""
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


def _quality_findings(ctx: MrContext, scores: Sequence[FileScore]) -> list[Finding]:
    quality = ctx.ci_config.quality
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


def _duplicate_checks(ctx: MrContext) -> list[str]:
    exact = [] if ctx.ci_config.duplicates.exact == "off" else ["duplicate-exact"]
    return [*exact, "duplicate-near", "duplicate-rule"]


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

    findings: list[Finding] = [
        *check_scope(changes, proposal, config),
        *check_count(changes, ci.limits.max_files_per_proposal),
        *check_modes(changes, ci.limits.allow_executable),
        *check_layout([c.path for c in present], config),
    ]
    # Content: the changed regular files and every collection file of the resulting tree.
    tree = gitio.read_tree(config, repo, head, env)
    collection_files = {
        path: oid
        for path, (mode, oid) in tree.items()
        if mode in REGULAR_MODES and _collection_file(path, config)
    }
    changed_blobs = {c.path: c.new_blob for c in present if c.new_mode in REGULAR_MODES}
    contents = gitio.blobs_bytes(
        config, repo, [*changed_blobs.values(), *collection_files.values()], env
    )
    for path, oid in changed_blobs.items():
        findings.extend(check_content(path, contents[oid], ci.limits))
        findings.extend(check_secrets(path, contents[oid], config))
    all_files = {
        path: contents[oid]
        for path, oid in collection_files.items()
        if sniff_binary(contents[oid]) is None
    }
    texts = {path: all_files[path] for path in changed_blobs if path in all_files}
    for path, data in texts.items():
        findings.extend(kiro_limit_findings(path, data, config.lint))

    outcome: LintOutcome = lint_changed(
        config, texts, {p: contents[oid] for p, oid in collection_files.items()}
    )
    findings.extend(outcome.findings)

    stale_checks, stale = _staleness(ctx, target, head)
    findings.extend(stale)
    dupes = ci.duplicates
    findings.extend(
        duplicate_findings(
            texts,
            all_files,
            mode=dupes.exact,
            near_threshold=dupes.near_threshold,
            short_text_words=dupes.short_text_words,
            short_text_ratio=dupes.short_text_ratio,
            rule_min_words=dupes.rule_min_words,
            global_dir=config.remote.global_dir,
        )
    )
    scores = _scores(ctx, texts, all_files, findings, outcome.report)
    findings.extend(_quality_findings(ctx, scores))

    checks = [*BASE_CHECKS, *stale_checks, *_duplicate_checks(ctx), "quality"]
    summary = Summary(
        kind="mr",
        exit_code=exit_code_of(findings),
        findings=tuple(findings),
        checks_run=tuple(dict.fromkeys(checks)),
        scores=tuple(scores),
        proposal=proposal,
        changed=tuple(c.path for c in changes),
    )
    return MrResult(summary, outcome.report, outcome.fixes)


def run_mr(ctx: MrContext) -> Summary:
    """Gate one merge request: every finding and the exit code (lowest gating code)."""
    return evaluate_mr(ctx).summary
