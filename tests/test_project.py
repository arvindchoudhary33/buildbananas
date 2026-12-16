"""The project's steps and console host on their own, with no front end."""

from pathlib import Path

import pytest
from conftest import issue
from test_chat_service import Opened
from test_tasks import serve

from buildbananas.core.models import Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import tasks as tasks_module
from buildbananas.services.chat_service import Closed
from buildbananas.services.project import ProjectService
from buildbananas.services.tasks import StepError

TODO = issue(2, "Two", "design")
AT_GATE = issue(2, "Two", "design", "In Review", "started")


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Opened:
    return Opened(monkeypatch, tmp_path)


def project_of(opened: Opened) -> ProjectService:
    return ProjectService(opened.chats.tasks, opened.chats)


def record_starts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    started: list[str] = []

    async def start_job(root: Path, repo: str, issue: Issue) -> str | None:
        started.append(issue.identifier)
        return None

    monkeypatch.setattr(tasks_module, "start_job", start_job)
    return started


async def test_closing_a_task_closes_its_chat(
    monkeypatch: pytest.MonkeyPatch, opened: Opened
) -> None:
    serve(monkeypatch, [TODO])
    await opened.open()

    async def set_status(api_key: str, issue: Issue, status: str) -> None:
        pass

    monkeypatch.setattr(tasks_module, "set_status", set_status)
    done = await project_of(opened).close_task(TODO)
    assert done == "PRE-2 closed (Canceled)"
    assert opened.lines[-1] == Closed()
    assert not opened.chats.is_open


async def test_s_starts_the_stage_agent(
    monkeypatch: pytest.MonkeyPatch, opened: Opened
) -> None:
    started = record_starts(monkeypatch)
    project = project_of(opened)
    assert await project.run(TODO) == ("Started the design agent on PRE-2", None)
    assert started == ["PRE-2"]
    assert ("jobs", False) in opened.spawned.groups
    assert not project.tasks.finishing


async def test_a_step_that_fails_says_where_it_stopped(
    monkeypatch: pytest.MonkeyPatch, opened: Opened
) -> None:
    started = record_starts(monkeypatch)
    # Linear still shows the task in design after the approve.
    serve(monkeypatch, [AT_GATE])
    approved: list[str] = []

    async def approve(api_key: str, workflow: Workflow, issue: Issue) -> str:
        approved.append(issue.identifier)
        return "Todo"

    monkeypatch.setattr(tasks_module, "approve", approve)
    project = project_of(opened)
    project.store.set_issues([AT_GATE], "live", 0.0)
    with pytest.raises(StepError) as raised:
        await project.run(AT_GATE)
    assert str(raised.value).startswith("Stopped at step 1 of 2 (")
    assert "Linear does not show PRE-2 in build yet" in str(raised.value)
    assert approved == ["PRE-2"]
    assert started == []
