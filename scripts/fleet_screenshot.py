"""Write a screenshot of the fleet application as SVG (docs/images/fleet.svg).

Usage: uv run python scripts/fleet_screenshot.py docs/images/fleet.svg

The report is built in memory: five invented repositories on gitlab.example.com, one in
each main state. Nothing on the machine is read or changed.
"""

import asyncio
import sys
from pathlib import Path

from steersync import __version__
from steersync.config import Config
from steersync.fleet import Counts, FileChange, FleetReport, Outcome, RemoteStatus, RepoStatus
from steersync.fleet_app import Deps, FleetApp
from steersync.fleet_view import Action
from steersync.progress import OnTick

HOME = "/home/jdoe"
REMOTE = "gitlab.example.com:team/kiro-project-configs"


def report() -> FleetReport:
    def repo(name: str, state: str, **fields: object) -> RepoStatus:
        return RepoStatus.model_validate(
            {
                "path": f"{HOME}/code/{name}",
                "project": f"platform/{name}",
                "remote": REMOTE,
                "state": state,
                **fields,
            }
        )

    pushes = ("api-design.md", "python-cli.md", "testing.md")
    return FleetReport(
        remotes=(
            RemoteStatus(url=REMOTE, commit="d52d9192e4", offline=False, cache_age_seconds=10),
        ),
        repositories=(
            repo(
                "app-registration",
                "local-ahead",
                push=Counts(3, 0, 0),
                files=tuple(FileChange("steering", name, "push", "add") for name in pushes),
                proposals=("kiro-config/platform/app-registration/jdoe-1",),
            ),
            repo(
                "billing",
                "diverged",
                pull=Counts(0, 1, 0),
                conflicts=("steering/rules.md",),
                files=(FileChange("steering", "rules.md", "conflict", "both"),),
            ),
            repo(
                "infra-api",
                "central-ahead",
                pull=Counts(0, 2, 0),
                files=(
                    FileChange("steering", "infra.md", "pull", "update"),
                    FileChange("skills", "deploy/SKILL.md", "pull", "update"),
                ),
            ),
            repo(
                "search",
                "proposed",
                push=Counts(1, 0, 0),
                proposal="kiro-config/platform/search/jdoe-2",
                merge_request="https://gitlab.example.com/team/kiro-project-configs/-/merge_requests/9",
                merge_request_iid=9,
                proposals=("kiro-config/platform/search/jdoe-2",),
            ),
            repo("user-api", "in-sync"),
        ),
    )


def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
    del on_tick
    return Outcome(
        path=row.path,
        project=row.project,
        action="push" if action == "push" else "pull",
        status="done",
        detail="ok",
    )


def ignore(value: object) -> None:
    del value


async def screenshot() -> str:
    fixed = report()
    app = FleetApp(
        Deps(
            collect=lambda _include_global: fixed,
            run=run,
            open_url=ignore,
            copy=ignore,
            version=__version__,
            home=HOME,
            ui=Config().ui,
            include_global=False,
        )
    )
    async with app.run_test(size=(132, 24)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()
        return app.export_screenshot(title="steersync fleet")


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: fleet_screenshot.py OUT.svg", file=sys.stderr)
        return 2
    out = Path(argv[0])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(asyncio.run(screenshot()), encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
