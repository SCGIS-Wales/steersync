"""R10: open proposals for the same project that change the same files (advisory).

The open merge requests into the target branch are listed once through the API; the other
proposals of this proposal's project have their ``refs/merge-requests/<iid>/head`` fetched
with git, their changed paths are taken against the merge base with the target, and the
path sets are intersected. Overlaps never fail the gate, and neither does a GitLab or git
failure: that becomes one note level finding.
"""

from collections import defaultdict
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import NamedTuple

from steersync import gitlab
from steersync.ci import gitio
from steersync.ci.branch import parse_proposal_branch
from steersync.ci.model import Finding
from steersync.config import Config
from steersync.errors import SteersyncError
from steersync.gitlab import GitLabClient, MrInfo
from steersync.gitops import redact_url, run_git
from steersync.logging_utils import redact

CHECK = "overlap"


class Overlap(NamedTuple):
    """One path that this proposal and another open merge request both change."""

    path: str
    iid: int
    author: str
    web_url: str


def overlapping_paths(
    mine: Collection[str], others: Mapping[int, tuple[MrInfo, Collection[str]]]
) -> list[Overlap]:
    """Every path of ``mine`` that another merge request changes too, by iid then path."""
    wanted = set(mine)
    return [
        Overlap(path, iid, info.author, info.web_url)
        for iid, (info, paths) in sorted(others.items())
        for path in sorted(wanted.intersection(paths))
    ]


def overlap_findings(overlaps: Collection[Overlap]) -> list[Finding]:
    """One advisory warning per other merge request, naming its author and the shared files."""
    by_mr: dict[int, list[Overlap]] = defaultdict(list)
    for item in overlaps:
        by_mr[item.iid].append(item)
    findings: list[Finding] = []
    for iid, items in sorted(by_mr.items()):
        paths = sorted({o.path for o in items})
        first = items[0]
        author = f" by @{first.author}" if first.author else ""
        link = f" ({first.web_url})" if first.web_url else ""
        findings.append(
            Finding(
                CHECK,
                paths[0],
                "warning",
                f"open merge request !{iid}{author} also changes {', '.join(paths)}{link}; "
                "agree with its author on who changes what before merging",
            )
        )
    return findings


def _merge_base(config: Config, repo: Path, a: str, b: str, env: Mapping[str, str] | None) -> str:
    result = run_git(config, ["merge-base", a, b], cwd=repo, env=gitio._env(env))
    return result.stdout.strip()


def _skipped(reason: str, secrets: Collection[str]) -> Finding:
    text = redact(redact_url(" ".join(reason.split())))
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return Finding(CHECK, None, "note", f"overlap check skipped: {text}")


def find_overlaps(
    config: Config,
    repo: Path,
    *,
    client: GitLabClient,
    my_iid: int,
    target_ref: str,
    my_paths: Collection[str],
    project: str | None,
    env: Mapping[str, str] | None = None,
) -> list[Finding]:
    """Advisory findings for the other open proposals of ``project`` sharing a changed path.

    ``project`` is the proposal's project slug, ``None`` for a global proposal. Merge
    requests from other source projects (forks) are ignored. Never raises for GitLab or
    git failures; they become one ``overlap check skipped`` note.
    """
    if not my_paths:
        return []
    target_branch = target_ref.removeprefix("origin/")
    own_project = (env or {}).get("CI_PROJECT_ID", "").strip()
    try:
        listed = gitlab.open_merge_requests_detailed(client, target_branch)
        candidates: dict[int, MrInfo] = {}
        for info in listed:
            if info.iid == my_iid:
                continue
            if own_project and info.source_project_id not in (None, int_or_none(own_project)):
                continue
            proposal = parse_proposal_branch(config, info.source_branch)
            if proposal is not None and proposal.project == project:
                candidates[info.iid] = info
        if not candidates:
            return []
        heads = gitio.fetch_mr_heads(config, repo, list(candidates), env=env)
        target = gitio.resolve(config, repo, target_ref, env)
        others: dict[int, tuple[MrInfo, Collection[str]]] = {}
        for iid, head in heads.items():
            base = _merge_base(config, repo, target, head, env)
            changes = gitio.changed_files(config, repo, base, head, env)
            others[iid] = (candidates[iid], {c.path for c in changes})
    except SteersyncError as exc:
        return [_skipped(str(exc), [client.token])]
    return overlap_findings(overlapping_paths(my_paths, others))


def int_or_none(text: str) -> int | None:
    return int(text) if text.isdigit() else None
