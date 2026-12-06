"""Scheduled housekeeping of open proposals (R14).

Run by a GitLab schedule on the default branch, never by a merge request:

- **Superseded:** of the open proposals of one user for one project (or for the global
  scope), only the newest stays open; the others are closed with a note naming it.
- **Stale:** a proposal with no activity for ``housekeeping.stale_days`` gets one note
  (carrying a hidden marker) and the ``<prefix>::stale`` label.
- **Closed when still idle:** a labelled proposal still idle after
  ``housekeeping.close_after_days`` is closed, but only once its warning is at least
  ``close_after_days - stale_days`` days old, so nobody is closed without notice.
- **Active again:** a labelled proposal with new activity loses the label.

Only proposal branches of the project itself are touched: other branches and merge
requests from forks are left alone. Activity is the newest note that is not the stale
warning (pushes add a system note), or the merge request's ``updated_at`` while it has no
stale label. Planning is pure; :func:`run_housekeeping` applies the plan through
``steersync.gitlab`` and reports every action, done or failed.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal, NamedTuple

from steersync import gitlab
from steersync.ci.branch import parse_proposal_branch
from steersync.ci.ci_config import CiConfig
from steersync.config import Config
from steersync.errors import GitLabError

STALE_MARKER = "steersync-ci:stale v1"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

ActionKind = Literal["close-superseded", "comment-stale", "close-stale", "unmark-stale"]


class Action(NamedTuple):
    kind: ActionKind
    iid: int
    branch: str
    url: str
    reason: str


class Outcome(NamedTuple):
    action: Action
    done: bool  # False in a dry run or when GitLab failed
    error: str = ""


class HousekeepingResult(NamedTuple):
    outcomes: tuple[Outcome, ...]
    considered: int  # open proposals of this project
    ignored: int  # open merge requests that are not proposals, or come from forks
    dry_run: bool

    @property
    def exit_code(self) -> int:
        return GitLabError.exit_code if any(o.error for o in self.outcomes) else 0


class Activity(NamedTuple):
    """When a proposal last moved, and when it was warned (None when never)."""

    last: datetime
    warned_at: datetime | None


class HousekeepingContext(NamedTuple):
    config: Config
    ci_config: CiConfig
    client: gitlab.GitLabClient
    target_branch: str
    project_id: int | None = None  # CI_PROJECT_ID: merge requests from elsewhere are forks
    dry_run: bool = False
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


def stale_label(ci_config: CiConfig) -> str:
    return f"{ci_config.reporting.label_prefix}::stale"


def _owner(config: Config, mr: gitlab.MrInfo) -> tuple[str, str] | None:
    """(scope or project, user) of a proposal branch; None for any other branch."""
    proposal = parse_proposal_branch(config, mr.source_branch)
    if proposal is None:
        return None
    return proposal.project or proposal.scope, proposal.user


def _newest_first(mr: gitlab.MrInfo) -> tuple[datetime, int]:
    return mr.created_at or EPOCH, mr.iid


def plan_superseded(config: Config, proposals: Sequence[gitlab.MrInfo]) -> list[Action]:
    """Close every proposal that a newer one of the same user and project supersedes."""
    groups: dict[tuple[str, str], list[gitlab.MrInfo]] = {}
    for mr in proposals:
        owner = _owner(config, mr)
        if owner is not None:
            groups.setdefault(owner, []).append(mr)
    actions: list[Action] = []
    for (where, user), mrs in sorted(groups.items()):
        newest, *older = sorted(mrs, key=_newest_first, reverse=True)
        actions.extend(
            Action(
                "close-superseded",
                mr.iid,
                mr.source_branch,
                mr.web_url,
                f"superseded by !{newest.iid}, a newer proposal of {user} for {where}",
            )
            for mr in older
        )
    return sorted(actions, key=lambda a: a.iid)


def activity_of(mr: gitlab.MrInfo, notes: Sequence[gitlab.Note] | None) -> Activity:
    """The last activity of ``mr``; ``notes`` are read only for a labelled proposal.

    Without notes the merge request's ``updated_at`` stands for its activity. With notes
    it is the newest note that is not the stale warning (or the creation time), because
    the warning and the label change both move ``updated_at``.
    """
    created = mr.created_at or EPOCH
    if notes is None:
        return Activity(mr.updated_at or created, None)
    warnings = [n for n in notes if gitlab.has_marker(n.body, STALE_MARKER)]
    others = [n.created_at for n in notes if n not in warnings and n.created_at]
    warned = [n.created_at for n in warnings if n.created_at]
    return Activity(max([created, *others]), max(warned) if warned else None)


def plan_staleness(
    mr: gitlab.MrInfo, activity: Activity, ci_config: CiConfig, now: datetime
) -> Action | None:
    """The one staleness action for ``mr``, if any."""
    settings = ci_config.housekeeping
    label = stale_label(ci_config)
    labelled = label in mr.labels
    idle = now - activity.last
    days = idle.days
    stale_after = timedelta(days=settings.stale_days)
    notice = timedelta(days=settings.close_after_days - settings.stale_days)

    def action(kind: ActionKind, reason: str) -> Action:
        return Action(kind, mr.iid, mr.source_branch, mr.web_url, reason)

    if labelled and idle < stale_after:
        return action("unmark-stale", f"active again ({days} day(s) since the last activity)")
    if labelled and idle >= timedelta(days=settings.close_after_days):
        warned = activity.warned_at
        if warned is None or now - warned >= notice:
            return action("close-stale", f"no activity for {days} day(s)")
        return None
    if not labelled and idle >= stale_after:
        return action("comment-stale", f"no activity for {days} day(s)")
    return None


def stale_note(ci_config: CiConfig, days: int) -> str:
    settings = ci_config.housekeeping
    return (
        f"<!-- {STALE_MARKER} -->\n"
        f"This proposal has had no activity for {days} days. It will be closed when it "
        f"has had none for {settings.close_after_days} days. Push a change or add a "
        "comment to keep it open.\n"
    )


def close_note(action: Action) -> str:
    if action.kind == "close-superseded":
        return f"Closed by the Kiro gate housekeeping: {action.reason}.\n"
    return (
        f"Closed by the Kiro gate housekeeping: {action.reason}. Reopen it, or propose "
        "again with `steersync sync`, to continue.\n"
    )


def _apply(ctx: HousekeepingContext, action: Action, days: int) -> None:
    client, label = ctx.client, stale_label(ctx.ci_config)
    if action.kind in {"close-superseded", "close-stale"}:
        gitlab.close_merge_request(client, action.iid, close_note(action))
    elif action.kind == "comment-stale":
        gitlab.add_note(client, action.iid, stale_note(ctx.ci_config, days))
        gitlab.set_labels(client, action.iid, add=[label])
    else:
        gitlab.set_labels(client, action.iid, remove=[label])


def _own(ctx: HousekeepingContext, mr: gitlab.MrInfo) -> bool:
    """A proposal branch of this project (not a fork, not some other branch)."""
    fork = (
        ctx.project_id is not None
        and mr.source_project_id is not None
        and mr.source_project_id != ctx.project_id
    )
    return not fork and parse_proposal_branch(ctx.config, mr.source_branch) is not None


def plan(
    ctx: HousekeepingContext,
    open_mrs: Sequence[gitlab.MrInfo],
    notes_of: Callable[[int], Sequence[gitlab.Note]],
) -> tuple[list[tuple[Action, int]], int]:
    """Every action with the idle days it reports, and how many proposals were considered."""
    proposals = [mr for mr in open_mrs if _own(ctx, mr)]
    now = ctx.now()
    superseded = (
        plan_superseded(ctx.config, proposals)
        if ctx.ci_config.housekeeping.close_superseded
        else []
    )
    closing = {a.iid for a in superseded}
    planned: list[tuple[Action, int]] = [(a, 0) for a in superseded]
    label = stale_label(ctx.ci_config)
    for mr in sorted(proposals, key=lambda m: m.iid):
        if mr.iid in closing:
            continue
        notes = notes_of(mr.iid) if label in mr.labels else None
        activity = activity_of(mr, notes)
        action = plan_staleness(mr, activity, ctx.ci_config, now)
        if action is not None:
            planned.append((action, (now - activity.last).days))
    return planned, len(proposals)


def run_housekeeping(ctx: HousekeepingContext) -> HousekeepingResult:
    """List the open proposals, plan, and apply each action unless this is a dry run.

    Listing failures raise GitLabError; a failed action is reported and the rest go on.
    """
    open_mrs = gitlab.open_merge_requests_detailed(ctx.client, ctx.target_branch)
    planned, considered = plan(ctx, open_mrs, lambda iid: gitlab.list_notes(ctx.client, iid))
    outcomes: list[Outcome] = []
    for action, days in planned:
        if ctx.dry_run:
            outcomes.append(Outcome(action, done=False))
            continue
        try:
            _apply(ctx, action, days)
        except GitLabError as exc:
            outcomes.append(Outcome(action, done=False, error=str(exc)))
        else:
            outcomes.append(Outcome(action, done=True))
    return HousekeepingResult(tuple(outcomes), considered, len(open_mrs) - considered, ctx.dry_run)


_TITLES: Mapping[ActionKind, str] = {
    "close-superseded": "closed (superseded)",
    "comment-stale": "warned (stale)",
    "close-stale": "closed (stale)",
    "unmark-stale": "stale label removed",
}


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def render_report(result: HousekeepingResult, when: datetime) -> str:
    """The Markdown report of one run: every action and whether it was done."""
    mode = " (dry run: nothing was changed)" if result.dry_run else ""
    lines = [
        f"# Kiro gate housekeeping{mode}",
        "",
        (
            f"Run at {when.astimezone(UTC).strftime('%Y-%m-%d %H:%M UTC')}: "
            f"{result.considered} open proposal(s) considered, {result.ignored} other open "
            f"merge request(s) left alone, {len(result.outcomes)} action(s)."
        ),
        "",
    ]
    if not result.outcomes:
        lines.append("Nothing to do.")
        return "\n".join(lines) + "\n"
    lines += ["| Merge request | Branch | Action | Reason | Result |", "|---|---|---|---|---|"]
    for outcome in result.outcomes:
        action = outcome.action
        link = f"[!{action.iid}]({action.url})" if action.url else f"!{action.iid}"
        status = "done" if outcome.done else ("planned" if result.dry_run else "failed")
        if outcome.error:
            status = f"failed: {_cell(outcome.error)}"
        lines.append(
            f"| {link} | `{_cell(action.branch)}` | {_TITLES[action.kind]} "
            f"| {_cell(action.reason)} | {status} |"
        )
    return "\n".join(lines) + "\n"
