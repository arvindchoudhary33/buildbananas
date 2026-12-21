"""A front end's copy of a project in bananad: kept by events, in their order."""

import asyncio

import pytest
from bananad_harness import AT_GATE, TODO, WAIT, Running, next_line
from conftest import issue
from test_chat_service import FakeSession
from test_tasks import Spawned, serve

from buildbananas.bananad.client import NOT_RUNNING, Client
from buildbananas.bananad.remote import GONE, RemoteError, RemoteProject, Session
from buildbananas.core.workflow import Workflow
from buildbananas.services import chat_service as chat_service_module
from buildbananas.services import tasks as tasks_module
from buildbananas.services.chat import Notice, TextChunk
from buildbananas.services.chat_service import Cleared, Line, Said
from buildbananas.state.store import Notice as StoreNotice


def remote_of(running: Running) -> RemoteProject:
    async def connect() -> Client:
        return await running.client()

    return RemoteProject(str(running.repo), Session(connect), Spawned())


async def followed(remote: RemoteProject) -> RemoteProject:
    await remote.open()
    await remote.follow()
    return remote


async def test_a_chat_open_elsewhere_shows_from_its_start(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    async def open_task_chat(*args: object) -> FakeSession:
        return FakeSession()

    monkeypatch.setattr(chat_service_module, "open_task_chat", open_task_chat)
    other, project = await running.opened()
    await other.call("subscribe", project=project)
    await other.call("chat.open", project=project, task="PRE-2")
    await next_line(other, "changed")
    await other.call("chat.send", project=project, text="Hello")
    chats = running.daemon.projects[project].chats
    chats.deliver(chats.generation, TextChunk("Hi."))

    remote = remote_of(running)
    lines: list[Line] = []
    more = asyncio.Event()

    def heard(_: int, line: Line) -> None:
        lines.append(line)
        if line == TextChunk(" More."):
            more.set()

    remote.chats.subscribe(heard)
    await followed(remote)
    assert (remote.chats.identifier, remote.chats.state) == ("PRE-2", "open")
    assert lines == [Cleared(), Said("Hello"), TextChunk("Hi.")]

    chats.deliver(chats.generation, TextChunk(" More."))
    await asyncio.wait_for(more.wait(), WAIT)
    await remote.close()


async def test_a_reply_finds_the_events_sent_before_it_applied(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    created = issue(9, "Fix the board", "design")

    async def create_issue(
        api_key: str, workflow: Workflow, title: str, description: str = ""
    ) -> str:
        serve(monkeypatch, [TODO, AT_GATE, created])
        return created.identifier

    monkeypatch.setattr(tasks_module, "create_issue", create_issue)
    await running.opened()
    remote = await followed(remote_of(running))
    done = await remote.perform("new_task", None, "Fix the board")
    assert (done.text, done.task) == ("Created PRE-9: Fix the board", "PRE-9")
    assert remote.store.issues["PRE-9"] == created
    await remote.close()


async def test_bananad_going_away_is_told(running: Running) -> None:
    await running.opened()
    remote = await followed(remote_of(running))
    gone = asyncio.Event()
    remote.store.subscribe(
        lambda event: (
            gone.set()
            if isinstance(event, StoreNotice) and event.text == GONE
            else None
        )
    )
    for connection in list(running.daemon.connections):
        connection.close()
    await asyncio.wait_for(gone.wait(), WAIT)
    with pytest.raises(RemoteError, match="bananad closed the connection"):
        await remote.call("project.refresh")
    await remote.close()


async def test_no_bananad_says_how_to_start_it(running: Running) -> None:
    async def connect() -> Client:
        raise FileNotFoundError("no socket")

    remote = RemoteProject(str(running.repo), Session(connect), Spawned())
    with pytest.raises(RemoteError, match=NOT_RUNNING.replace("`", ".")):
        await remote.open()


def test_a_note_shows_only_here() -> None:
    remote = RemoteProject("/repo", Session(Client.connect), Spawned())
    lines: list[Line] = []
    remote.chats.subscribe(lambda _, line: lines.append(line))
    remote.chats.note("Waiting for your answer")
    assert lines == [Notice("Waiting for your answer")]


async def test_an_event_this_side_cannot_read_is_told_and_the_rest_go_on(
    running: Running,
) -> None:
    await running.opened()
    remote = await followed(remote_of(running))
    notices: list[str] = []
    remote.store.subscribe(
        lambda event: (
            notices.append(event.text) if isinstance(event, StoreNotice) else None
        )
    )
    remote.received({"project": remote.key, "type": "job"})
    assert notices[-1].startswith("bananad sent what this buildbananas cannot read")
    remote.received(
        {
            "project": remote.key,
            "type": "notice",
            "text": "Still here",
            "severity": "information",
        }
    )
    assert notices[-1] == "Still here"
    await remote.close()


async def test_an_older_bananad_says_to_restart_it(running: Running) -> None:
    remote = await followed(remote_of(running))
    with pytest.raises(RemoteError, match="bananad is older than this buildbananas"):
        await remote.call("no.such.method")
    await remote.close()
