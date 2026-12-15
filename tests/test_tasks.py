"""The task service on its own: no Textual, so any front end can drive it."""

from pathlib import Path

import pytest
from conftest import SAMPLE, issue

from buildbananas.core.models import Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import tasks as tasks_module
from buildbananas.services.linear import LinearError
from buildbananas.services.tasks import TaskService, Work
from buildbananas.services.worktree import WorktreeError
from buildbananas.state.cache import Cache
from buildbananas.state.files import WriteError
from buildbananas.state.store import CommentsFailed, Event, Notice, Store

TASK = issue(1, "One", "build", "In Review", "started")
COMMENTS = [Comment("bot", "**[builder]**\n\nBuilt it.", "2026-12-01T10:00:00Z")]


class Spawned:
    def __init__(self) -> None:
        self.work: list[tuple[Work, str, bool]] = []

    def __call__(self, work: Work, group: str, exclusive: bool) -> None:
        self.work.append((work, group, exclusive))

    @property
    def groups(self) -> list[tuple[str, bool]]:
        return [(group, exclusive) for _, group, exclusive in self.work]

    async def run_all(self) -> None:
        while self.work:
            work, _, _ = self.work.pop(0)
            await work()


def service(tmp_path: Path, spawned: Spawned, repo: str | None = None) -> TaskService:
    workflow = Workflow()
    return TaskService(
        "key",
        workflow,
        repo,
        Store(workflow),
        Cache(tmp_path / "cache"),
        tmp_path / "jobs",
        spawned,
        lambda: None,
    )


def heard(tasks: TaskService) -> list[Event]:
    events: list[Event] = []
    tasks.store.subscribe(events.append)
    return events


def serve(monkeypatch: pytest.MonkeyPatch, issues: list[Issue]) -> None:
    async def fetch_issues(api_key: str, project: str, team: str | None) -> list[Issue]:
        return list(issues)

    monkeypatch.setattr(tasks_module, "fetch_issues", fetch_issues)


def fail_comments(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
        raise LinearError("Linear is down")

    monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)


async def test_a_load_is_cached_for_the_next_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    serve(monkeypatch, SAMPLE)
    tasks = service(tmp_path, Spawned())
    await tasks.load_issues()
    assert tasks.store.sync.source == "live"

    spawned = Spawned()
    later = service(tmp_path, spawned)
    later.load_cache()
    assert later.store.sync.source == "cached"
    assert list(later.store.issues.values()) == SAMPLE
    assert spawned.groups == [("cache", False)]


async def test_a_failed_load_says_why_and_keeps_the_board(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    serve(monkeypatch, [TASK])
    tasks = service(tmp_path, Spawned())
    await tasks.load_issues()

    async def fetch_issues(api_key: str, project: str, team: str | None) -> list[Issue]:
        raise LinearError("Linear is down")

    monkeypatch.setattr(tasks_module, "fetch_issues", fetch_issues)
    events = heard(tasks)
    await tasks.load_issues()
    assert Notice("Linear is down", "error") in events
    assert tasks.store.sync.error == "Linear is down"
    assert list(tasks.store.issues) == ["PRE-1"]


async def test_comments_that_never_loaded_report_the_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fail_comments(monkeypatch)
    tasks = service(tmp_path, Spawned())
    events = heard(tasks)
    await tasks.load_discussion(TASK)
    assert events == [CommentsFailed("PRE-1", "Linear is down")]


async def test_comments_that_loaded_before_stay_and_warn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fail_comments(monkeypatch)
    tasks = service(tmp_path, Spawned())
    tasks.store.set_comments("PRE-1", COMMENTS)
    events = heard(tasks)
    await tasks.load_discussion(TASK)
    assert events == [
        Notice("PRE-1: could not refresh comments: Linear is down", "warning")
    ]
    assert tasks.store.comments["PRE-1"] == tuple(COMMENTS)


def test_a_failed_save_warns_once(tmp_path: Path) -> None:
    tasks = service(tmp_path, Spawned())
    events = heard(tasks)

    def write() -> None:
        raise WriteError("Could not write the cache")

    tasks.write_file(write)
    tasks.write_file(write)
    assert events == [Notice("Could not write the cache", "warning")]


async def test_a_reject_reloads_the_tasks_comments_in_its_own_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    serve(monkeypatch, [TASK])
    sent: list[str] = []

    async def reject(api_key: str, workflow: Workflow, issue: Issue, text: str) -> str:
        sent.append(text)
        return "build"

    async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
        return COMMENTS

    monkeypatch.setattr(tasks_module, "reject", reject)
    monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)
    spawned = Spawned()
    tasks = service(tmp_path, spawned)
    assert await tasks.reject(TASK, "Not yet") == "PRE-1 sent back to build"
    assert sent == ["Not yet"]
    assert spawned.groups == [("comments-PRE-1", True)]
    await spawned.run_all()
    assert tasks.store.comments["PRE-1"] == tuple(COMMENTS)


async def test_a_build_is_not_approved_without_a_repo_to_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def approve(api_key: str, workflow: Workflow, issue: Issue) -> str:
        raise AssertionError("approved without a check")

    monkeypatch.setattr(tasks_module, "approve", approve)
    tasks = service(tmp_path, Spawned())
    with pytest.raises(WorktreeError, match="No repo is set"):
        await tasks.approve(TASK)
