import asyncio
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import httpx
import pytest

from buildbananas.core.jobs import Job, JobState, JobStatus
from buildbananas.core.models import Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import linear as linear_module
from buildbananas.services import tasks as tasks_module
from buildbananas.ui.app import BuildBananasApp

# A real bananad on a socket, for the tests of it and of its front ends.
pytest_plugins = ["bananad_harness"]

WAIT_LIMIT = 10
# 2025-12-02 10:06:40 UTC: the clock the sample ages are read against.
NOW = 1_764_670_000.0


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
    updated_at: str = "",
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
        updated_at=updated_at,
    )


SAMPLE = [
    issue(336, "Background runner so agents survive closing the TUI", "design",
          "In Review", "started", "Move agent runs out of the TUI process.",
          "2025-12-02T07:06:40.000Z"),
    issue(371, "Per-task chat in the TUI to refine a stage output", "design",
          "In Review", "started", updated_at="2025-12-02T09:55:12.000Z"),
    issue(364, "Session token guard: hand off to a new session", "design",
          updated_at="2025-12-01T08:00:00.000Z"),
    issue(391, "Linear webhooks instead of polling", "design", "In Progress", "started",
          updated_at="2025-12-02T09:01:00.000Z"),
    issue(304, "Per-project setup flow in the TUI", "build", "In Progress", "started",
          updated_at="2025-12-02T10:02:30.000Z"),
    issue(337, "Small fixes: reject guard and .gitignore", "build", "Done", "completed",
          updated_at="2025-11-28T16:20:00.000Z"),
    issue(335, "Build stage with a git worktree per task", "build", "Done", "completed",
          updated_at="2025-11-20T12:00:00.000Z"),
    issue(390, "Verify stage: run the checks in the task worktree", "verify",
          updated_at="2025-11-30T18:45:00.000Z"),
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
    "PRE-304": [
        Comment(
            "bot",
            "**[builder]**\n\n"
            "Added a first-run setup screen that asks for the repo path and the "
            "Linear project, saves them to config.toml and reloads the board.\n\n"
            "**Worktree:** `/home/me/.buildbananas-worktrees/PRE-304`\n"
            "**Branch:** `bb/PRE-304`\n\n"
            "**Checks:** ruff check ok; ruff format ok; pytest 421 passed ok\n\n"
            "```\n M src/buildbananas/ui/app.py\n```\n\n"
            "| File | + | - |\n|---|--:|--:|\n"
            "| `ui/widgets/setup.py` | 148 | 0 |\n"
            "| `core/settings.py` | 31 | 6 |\n"
            "| `ui/app.py` | 22 | 3 |\n"
            "| `tests/test_setup.py` | 96 | 0 |\n\n"
            "```fish\ngit commit -m 'feat(setup): add a first-run project setup screen'\n```",
            "2026-12-01T12:00:00Z",
        ),
    ],
    "PRE-371": [
        Comment(
            "bot",
            "**[designer]**\n\n## Approach\nA chat per task.",
            "2026-12-01T09:00:00Z",
        ),
        Comment(
            "arvind",
            "Keep the chat in the right pane, never stacked under the task.",
            "2026-12-01T10:00:00Z",
        ),
        Comment(
            "bot",
            "**[designer]**\n\n"
            "## Approach\n"
            "- Swap the workspace between the task and its chat, so only one shows at a time.\n"
            "- The chat keeps its session while hidden.\n\n"
            "## Files to change\n"
            "- `ui/app.py`: show_workspace\n"
            "- `ui/widgets/chat_dock.py`\n"
            "- `ui/widgets/detail.py`\n"
            "- `tests/test_chat_dock.py`\n\n"
            "## Risks\n"
            "1. A hidden chat still streams, so its cost grows unseen.\n\n"
            "## Open questions\n"
            "1. Should `c` on another task close the open chat, or keep both?\n"
            "2. Show the chat's cost in the status line?\n",
            "2026-12-01T12:00:00Z",
        ),
    ],
}


@pytest.fixture(autouse=True)
def no_linear(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No test may reach Linear. A request would also leave a connection on the
    test's loop in the shared client, which a later test then fails to close.
    Checked at the end, since background work may only log the failure."""
    requests: list[str] = []

    def shared_client() -> httpx.AsyncClient:
        requests.append("Linear")
        raise httpx.ConnectError("no Linear in tests")

    monkeypatch.setattr(linear_module, "_shared_client", shared_client)
    yield
    assert requests == [], "a test sent a request to the real Linear API"


@pytest.fixture
def make_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    def make(
        keymap: str | None = None, issues: Sequence[Issue] = SAMPLE
    ) -> BuildBananasApp:
        async def fetch_issues(
            api_key: str, project: str, team: str | None
        ) -> list[Issue]:
            return list(issues)

        async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
            return list(DISCUSSION.get(issue.identifier, []))

        monkeypatch.setattr(tasks_module, "fetch_issues", fetch_issues)
        monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)
        path = tmp_path / "keymap.toml"
        if keymap is not None:
            path.write_text(keymap, encoding="utf-8")
        return BuildBananasApp(
            "key",
            Workflow(),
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
