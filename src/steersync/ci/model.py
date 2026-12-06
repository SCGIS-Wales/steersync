"""Records shared by every CI gate check. Records only: no behaviour beyond rendering.

Exit codes (requirement section 3): existing steersync codes keep their meaning (3 git,
4 lint, 9 GitLab API); the gate adds 20 (scope, layout, junk or secret), 21 (behind the
target or conflicting) and 22 (gating duplicate). When several checks fail the gate exits
with the lowest code and reports all of them.
"""

from typing import Literal, NamedTuple

EXIT_OK = 0
EXIT_LINT = 4
EXIT_SCOPE = 20  # scope, layout, junk or secret
EXIT_BEHIND = 21  # behind the target branch, or a trial merge conflicts
EXIT_DUPLICATE = 22  # a gating exact duplicate

Level = Literal["error", "warning", "note"]
ChangeStatus = Literal["A", "M", "D", "T"]  # added, modified, deleted, type changed


class Change(NamedTuple):
    """One path changed between the merge base and the proposal head (git diff --raw)."""

    path: str  # POSIX, relative to the repository root
    status: ChangeStatus
    old_mode: str  # "000000" when added
    new_mode: str  # "000000" when deleted; "100644", "100755", "120000", "160000"
    new_blob: str  # object id of the new content, "0" * 40 when deleted


class Finding(NamedTuple):
    """One problem found by one check.

    ``check`` is a stable kebab-case id (``scope``, ``layout``, ``junk-symlink``,
    ``secret``, ``lint``, ``kiro-limit``, ``duplicate-exact``, ``duplicate-near``,
    ``behind-target``, ...). ``exit_code`` is what this finding contributes when it gates
    (0 for advisory findings). ``message`` never contains a secret value.
    """

    check: str
    path: str | None
    level: Level
    message: str
    exit_code: int = 0
    line: int | None = None
    secret: bool = False  # Code Quality severity "critical"


class Proposal(NamedTuple):
    """A steersync proposal branch, parsed back from its name."""

    branch: str
    scope: Literal["project", "global"]
    project: str | None  # "group/app" for a project proposal, None for a global one
    user: str
    content_hash: str | None  # None for the stable "{user}" form


class FileScore(NamedTuple):
    """The quality score of one file (section 6 rubric)."""

    path: str
    score: int  # 0 to 100
    grade: Literal["A", "B", "C", "D", "F"]
    signals: dict[str, int]  # signal name -> points earned (each up to its weight)


class Summary(NamedTuple):
    """What a gate run found: the input of every report renderer."""

    kind: Literal["mr", "main", "housekeeping"]
    exit_code: int
    findings: tuple[Finding, ...]
    checks_run: tuple[str, ...]  # every check id that ran, so JUnit lists passes too
    scores: tuple[FileScore, ...] = ()
    proposal: Proposal | None = None
    changed: tuple[str, ...] = ()


def exit_code_of(findings: tuple[Finding, ...] | list[Finding]) -> int:
    """The lowest non-zero exit code of the gating findings, or 0."""
    codes = [f.exit_code for f in findings if f.exit_code]
    return min(codes) if codes else EXIT_OK
