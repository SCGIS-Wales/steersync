"""Lint and format the files a merge request changes (requirement R5).

The linter is ``steersync lint`` itself: :func:`steersync.lint.lint_paths` with each file's
collection profile, exactly as ``steersync lint <paths>`` lints explicit paths, and the
``lint --fix --diff`` planner (:func:`steersync.fixes.engine.plan_fixes`) for formatting.
Both need files on disk (references, agent resources), so the files of every scope a
merge request touches are written, from the proposal's blobs, into a temporary directory
laid out as a developer's workspace (``.kiro/steering/...``) or Kiro home
(``~/.kiro/steering/...``). Nothing there is ever run: plain files only, no modes, no links.

Every finding names the central path; its message names the local path a developer passes
to ``steersync lint --fix``.
"""

import tempfile
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import NamedTuple, cast

from steersync.ci.kiro_limits import CHECK as KIRO_LIMIT
from steersync.ci.kiro_limits import LIMIT_RULES, MAPPED_RULES
from steersync.ci.layout import PathVerdict, classify_path
from steersync.ci.model import EXIT_LINT, Finding, Level
from steersync.config import CollectionConfig, Config, LintProfile
from steersync.fixes import engine
from steersync.fixes.model import FileFix
from steersync.lint import LintFinding, LintReport, is_secret_rule, lint_document, lint_paths
from steersync.steering import FileSpec, document_from_bytes

CHECK = "lint"
KIRO_HOME = "~/.kiro"
SEVERITY_ORDER = {"info": 0, "warning": 1, "error": 2}
_LEVEL: dict[str, Level] = {"error": "error", "warning": "warning", "info": "note"}


class LintOutcome(NamedTuple):
    """What linting the changed files found."""

    report: LintReport  # every lint finding, with central paths (for lint.sarif)
    fixes: tuple[FileFix, ...]  # pending safe fixes, path = central path, diff = local path
    findings: tuple[Finding, ...]  # gating lint and mapped kiro-limit findings


class _Place(NamedTuple):
    central: str
    local: str  # the path a developer passes to steersync lint
    collection: str
    scope: tuple[str, str | None]  # ("global", None) or ("project", slug)


def _rest(path: str, verdict: PathVerdict, config: Config) -> str:
    """The path inside the collection directory."""
    settings = config.collections[cast(str, verdict.collection)]
    central_dir = settings.central_dir or cast(str, verdict.collection)
    if verdict.scope == "global":
        prefix = f"{config.remote.global_dir}/{central_dir}/"
    else:
        prefix = f"{config.remote.projects_dir}/{verdict.project}/{central_dir}/"
    return path.removeprefix(prefix)


def _join(directory: str, rest: str) -> str:
    return PurePosixPath(directory, rest).as_posix() if directory != "." else rest


def place_of(path: str, config: Config) -> _Place | None:
    """Where a central collection file lives on a developer's machine; None when nowhere."""
    verdict = classify_path(path, config)
    if (
        not verdict.allowed
        or verdict.collection is None
        or verdict.scope
        not in {
            "global",
            "project",
        }
    ):
        return None
    settings = config.collections[verdict.collection]
    rest = _rest(path, verdict, config)
    if verdict.scope == "global":
        local = f"{KIRO_HOME}/{_join(cast(str, settings.global_path), rest)}"
        return _Place(path, local, verdict.collection, ("global", None))
    local = _join(cast(str, settings.workspace_path), rest)
    return _Place(path, local, verdict.collection, ("project", verdict.project))


def local_path(path: str, config: Config) -> str | None:
    """The workspace (``.kiro/...``) or Kiro home (``~/.kiro/...``) path of a central path."""
    place = place_of(path, config)
    return place.local if place is not None else None


def fix_command(local: str) -> str:
    return f"steersync lint --fix {local}"


def _write(root: Path, local: str, data: bytes) -> Path:
    """Write ``data`` at ``root/local``; ``local`` comes from a path classify_path accepted."""
    target = root / local.removeprefix("~/")  # the Kiro home is written under root/.kiro
    if not target.resolve().is_relative_to(root.resolve()):  # pragma: no cover - defensive
        msg = f"refusing to write outside the scratch workspace: {local}"
        raise ValueError(msg)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _relint(config: Config, root: Path | None) -> engine.Relint:
    def relint(target: engine.Target, text: str) -> Counter[str]:
        doc = document_from_bytes(target.label, text.encode("utf-8"))
        found = lint_document(
            doc,
            config.lint,
            root,
            profile=cast(LintProfile, target.profile),
            min_cli_version=config.kiro.min_cli_version,
        )
        return Counter(f.rule for f in found)

    return relint


def _has_secret(relint: engine.Relint) -> Callable[[engine.Target, str], bool]:
    def secret(target: engine.Target, text: str) -> bool:
        return any(is_secret_rule(rule) for rule in relint(target, text))

    return secret


class _ScopeRun(NamedTuple):
    report: LintReport
    fixes: tuple[FileFix, ...]


def _lint_scope(
    config: Config,
    root: Path,
    places: list[_Place],
    tree: Mapping[str, bytes],
    changed: Mapping[str, bytes],
) -> _ScopeRun:
    """Write the scope's files under ``root``, then lint and plan fixes for the changed ones."""
    is_global = places[0].scope[0] == "global"
    home = root / "home"
    base = home if is_global else root / "workspace"
    scope = places[0].scope
    for path, data in tree.items():
        place = place_of(path, config)
        if place is not None and place.scope == scope:
            _write(base, place.local, data)
    workspace_root = None if is_global else base
    on_disk: dict[str, _Place] = {}
    groups: dict[str, list[Path]] = {}
    targets: list[engine.Target] = []
    for place in places:
        written = _write(base, place.local, changed[place.central])
        label = str(written) if is_global else place.local
        on_disk[label] = place
        groups.setdefault(place.collection, []).append(written)
        profile = config.collections[place.collection].lint
        targets.append(engine.Target(written, place.local, profile))
    reports: list[LintReport] = []
    for name, files in groups.items():
        settings: CollectionConfig = config.collections[name]
        reports.append(
            lint_paths(
                files,
                config.lint,
                workspace_root,
                profile=settings.lint,
                spec=FileSpec(settings.include, settings.exclude, settings.max_depth),
                min_cli_version=config.kiro.min_cli_version,
            )
        )
    findings = tuple(
        finding._replace(path=on_disk[finding.path].central)
        for report in reports
        for finding in report.findings
        if finding.path in on_disk
    )
    relint = _relint(config, workspace_root)
    plan = engine.plan_fixes(
        targets,
        config.lint,
        relint=relint,
        secret=_has_secret(relint),
        dirty=lambda _path: False,
        allow_dirty=True,
        keep_line_endings=True,
    )
    by_local = {place.local: place.central for place in places}
    fixes = tuple(replace(fix, path=by_local[fix.path]) for fix in plan.fixes)
    return _ScopeRun(LintReport(findings, sum(r.checked for r in reports)), fixes)


def _gating(finding: LintFinding, local: str, fail_level: str) -> Finding | None:
    if is_secret_rule(finding.rule):
        return None  # check_secrets reports it, without the value
    if finding.rule in MAPPED_RULES:
        return Finding(
            KIRO_LIMIT,
            finding.path,
            "error",
            f"{finding.message} [{finding.rule}]",
            EXIT_LINT,
            finding.line,
        )
    if finding.rule in LIMIT_RULES:
        return None  # kiro_limits reports the hard limit itself
    if SEVERITY_ORDER[finding.severity] < SEVERITY_ORDER[fail_level]:
        return None
    return Finding(
        CHECK,
        finding.path,
        _LEVEL[finding.severity],
        f"[{finding.rule}] {finding.message}; run: {fix_command(local)}",
        EXIT_LINT,
        finding.line,
    )


def lint_changed(
    config: Config, changed: Mapping[str, bytes], tree: Mapping[str, bytes]
) -> LintOutcome:
    """Lint ``changed`` (central path -> text content) against the proposal's ``tree``.

    ``tree`` holds every collection file of the proposal head (central path -> bytes);
    only the scopes (``global`` or one project) of the changed files are written out.
    """
    places = [place for path in changed if (place := place_of(path, config)) is not None]
    by_scope: dict[tuple[str, str | None], list[_Place]] = {}
    for place in places:
        by_scope.setdefault(place.scope, []).append(place)
    reports: list[LintReport] = []
    fixes: list[FileFix] = []
    with tempfile.TemporaryDirectory(prefix="steersync-ci-lint-") as scratch:
        for index, group in enumerate(by_scope.values()):
            run = _lint_scope(config, Path(scratch) / f"s{index}", group, tree, changed)
            reports.append(run.report)
            fixes.extend(run.fixes)
    report = LintReport(
        tuple(f for r in reports for f in r.findings), sum(r.checked for r in reports)
    )
    local = {place.central: place.local for place in places}
    findings = [
        gating
        for finding in report.findings
        if (gating := _gating(finding, local[finding.path], config.lint.fail_level)) is not None
    ]
    findings.extend(
        Finding(
            CHECK,
            fix.path,
            "error",
            f"{local[fix.path]} is not formatted ({', '.join(fix.rules)}); "
            f"run: {fix_command(local[fix.path])}",
            EXIT_LINT,
        )
        for fix in fixes
    )
    return LintOutcome(report, tuple(fixes), tuple(findings))
