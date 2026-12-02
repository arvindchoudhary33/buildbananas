import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from buildbananas.core.jobs import Job, JobState, JobStatus
from buildbananas.core.models import Comment, Issue
from buildbananas.ui import app as app_module
from buildbananas.ui.app import BuildBananasApp

WAIT_LIMIT = 10


def job(identifier: str, status: JobStatus, stage: str = "design") -> Job:
    file_status = "running" if status == "stalled" else status
    state = JobState(identifier, stage, file_status, 1, 0.0, running_at=0.0)
    return Job(state, status, "boom" if status == "failed" else None)


def issue(
    number: int,
    title: str,
    stage: str,
    status: str = "Todo",
    status_type: str = "unstarted",
    description: str = "",
) -> Issue:
    return Issue(
        identifier=f"PRE-{number}",
        title=title,
        status=status,
        status_type=status_type,
        assignee="me",
        labels=(f"stage: {stage}", "Feature"),
        description=description,
        url=f"https://linear.app/x/PRE-{number}",
    )


SAMPLE = [
    issue(336, "Background runner so agents survive closing the TUI", "design",
          "In Review", "started", "Move agent runs out of the TUI process."),
    issue(371, "Per-task chat in the TUI to refine a stage output", "design",
          "In Review", "started"),
    issue(364, "Session token guard: hand off to a new session", "design"),
    issue(391, "Linear webhooks instead of polling", "design", "In Progress", "started"),
    issue(304, "Per-project setup flow in the TUI", "build", "In Progress", "started"),
    issue(337, "Small fixes: reject guard and .gitignore", "build", "Done", "completed"),
    issue(335, "Build stage with a git worktree per task", "build", "Done", "completed"),
    issue(390, "Verify stage: run the checks in the task worktree", "verify"),
]  # fmt: skip

DISCUSSION = {
    "PRE-336": [
        Comment(
            "bot",
            "**[designer]**\n\n## Approach\n- Run each stage as a user service.",
            "2026-12-01T10:00:00Z",
        ),
        Comment("arvind", "Fire and forget, max 3.", "2026-12-01T11:00:00Z"),
    ],
}


@pytest.fixture
def make_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    def make(
        keymap: str | None = None, issues: Sequence[Issue] = SAMPLE
    ) -> BuildBananasApp:
        async def fetch_issues(api_key: str, project: str) -> list[Issue]:
            return list(issues)

        async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
            return list(DISCUSSION.get(issue.identifier, []))

        monkeypatch.setattr(app_module, "fetch_issues", fetch_issues)
        monkeypatch.setattr(app_module, "fetch_comments", fetch_comments)
        path = tmp_path / "keymap.toml"
        if keymap is not None:
            path.write_text(keymap, encoding="utf-8")
        return BuildBananasApp(
            "key",
            "Agent Workflow Harness",
            None,
            keymap_path=path,
            cache_root=tmp_path / "cache",
            state_root=tmp_path / "state",
        )

    return make


async def wait_for(pilot, condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(WAIT_LIMIT):
        while not condition():
            await pilot.pause(0.02)
