"""bananad end to end: a real server on a socket, and the client front ends use."""

import asyncio
import json
import os
import shutil
import stat
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import issue
from test_chat_service import FakeSession
from test_tasks import serve, serve_jobs

from buildbananas.bananad import server as server_module
from buildbananas.bananad.client import BananadError, Client
from buildbananas.bananad.protocol import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    LINE_LIMIT,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    REFUSED,
)
from buildbananas.bananad.server import Connection, Daemon, Spawner, listening_socket
from buildbananas.bananad.units import service_unit, socket_unit
from buildbananas.core.models import Comment, Issue
from buildbananas.services import chat_service as chat_service_module
from buildbananas.services import tasks as tasks_module

TODO = issue(2, "Two", "design")
AT_GATE = issue(3, "Three", "design", "In Review", "started")
WAIT = 5


@pytest.fixture
def short_dir() -> Iterator[Path]:
    # A socket's path must fit in 108 bytes, which pytest's tmp_path may not.
    folder = Path(tempfile.mkdtemp(prefix="bb-"))
    yield folder
    shutil.rmtree(folder)


class Running:
    def __init__(self, daemon: Daemon, path: Path, repo: Path) -> None:
        self.daemon = daemon
        self.path = path
        self.repo = repo
        self.clients: list[Client] = []

    async def client(self) -> Client:
        client = await Client.connect(self.path)
        self.clients.append(client)
        return client

    async def opened(self) -> tuple[Client, str]:
        """A client, and the project it opened once Linear's tasks are in."""
        client = await self.client()
        snapshot = await client.call("project.open", path=str(self.repo))
        store = self.daemon.projects[snapshot["project"]].service.store
        loaded = asyncio.Event()

        def heard(_: object) -> None:
            if store.sync.source == "live" and not store.sync.refreshing:
                loaded.set()

        unsubscribe = store.subscribe(heard)
        heard(None)
        await asyncio.wait_for(loaded.wait(), WAIT)
        unsubscribe()
        return client, snapshot["project"]

    async def raw(self, *lines: str, expect: int) -> list[Any]:
        """The replies to `lines`, in any order: requests run side by side. A
        request sent after them is answered last, so nothing more is coming."""
        reader, writer = await asyncio.open_unix_connection(self.path)
        writer.write("".join(f"{line}\n" for line in lines).encode())
        await writer.drain()

        async def read() -> Any:
            return json.loads(await asyncio.wait_for(reader.readline(), WAIT))

        replies = [await read() for _ in range(expect)]
        writer.write(json.dumps(PING).encode() + b"\n")
        while (reply := await read()) != PONG:
            replies.append(reply)
        writer.close()
        return replies


PING = {"jsonrpc": "2.0", "method": "no.such", "id": "ping"}
PONG = {
    "jsonrpc": "2.0",
    "error": {"code": METHOD_NOT_FOUND, "message": "Method not found"},
    "id": "ping",
}


@pytest.fixture
async def running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, short_dir: Path
) -> AsyncIterator[Running]:
    repo = tmp_path / "repo"
    repo.mkdir()

    async def main_worktree(folder: str) -> str | None:
        return str(repo) if folder.startswith(str(repo)) else None

    async def fetch_comments(api_key: str, target: Issue) -> list[Comment]:
        return []

    monkeypatch.setattr(server_module, "main_worktree", main_worktree)
    monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)
    serve(monkeypatch, [TODO, AT_GATE])
    serve_jobs(monkeypatch, {})
    daemon = Daemon(
        {"LINEAR_API_KEY": "key"},
        tmp_path / "env",
        state_root=tmp_path / "state",
        cache_root=tmp_path / "cache",
        poll_seconds=3600,
    )
    path = short_dir / "bananad.sock"
    server = await asyncio.start_unix_server(
        daemon.connected, path=str(path), limit=LINE_LIMIT
    )
    state = Running(daemon, path, repo)
    yield state
    for client in state.clients:
        await client.close()
    server.close()
    await daemon.close()
    await server.wait_closed()


async def next_event(client: Client, kind: str) -> dict[str, Any]:
    while True:
        event = await asyncio.wait_for(client.events.get(), WAIT)
        if event["type"] == kind:
            return event


async def next_line(client: Client, kind: str) -> dict[str, Any]:
    """The next chat event with a line of `kind`."""
    while (event := await next_event(client, "chat"))["line"]["kind"] != kind:
        pass
    return event


async def refused(call: Any) -> BananadError:
    with pytest.raises(BananadError) as raised:
        await call
    return raised.value


async def test_a_project_opens_with_its_tasks(running: Running) -> None:
    client = await running.client()
    snapshot = await client.call("project.open", path=str(running.repo / "src"))
    assert snapshot["project"] == str(running.repo)
    assert snapshot["workflow"]["gate"] == "In Review"
    assert snapshot["chat"]["open"] is False
    # Linear answers in the background; another open finds the same project.
    await running.opened()
    again = await client.call("project.open", path=str(running.repo))
    assert {i["identifier"] for i in again["issues"]} == {"PRE-2", "PRE-3"}
    assert again["issues"][0]["stage"] == "design"


async def test_a_path_outside_a_repo_is_refused(running: Running) -> None:
    client = await running.client()
    error = await refused(client.call("project.open", path="/elsewhere"))
    assert (error.code, error.message) == (REFUSED, "/elsewhere is not in a git repo")
    error = await refused(client.call("project.open", path="relative"))
    assert error.code == INVALID_PARAMS


async def test_no_linear_key_says_where_to_put_it(running: Running) -> None:
    running.daemon.env = {}
    client = await running.client()
    error = await refused(client.call("project.open", path=str(running.repo)))
    assert error.code == REFUSED
    assert error.message.startswith("LINEAR_API_KEY is not set.")
    assert f"Put it in {running.daemon.env_file}" in error.message


async def test_a_project_must_be_opened_first(running: Running) -> None:
    client = await running.client()
    error = await refused(client.call("subscribe", project="/nowhere"))
    assert error.message == "/nowhere is not open: call project.open first"


async def test_subscribers_hear_what_changes(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    client, project = await running.opened()
    await client.call("subscribe", project=project)
    renamed = issue(2, "Two, renamed", "design")
    serve(monkeypatch, [renamed, AT_GATE])
    await client.call("project.refresh", project=project)
    event = await next_event(client, "issues")
    assert event["project"] == project
    assert [i["title"] for i in event["changed"]] == ["Two, renamed"]
    assert event["removed"] == []

    await client.call("unsubscribe", project=project)
    watcher = await running.client()
    await watcher.call("subscribe", project=project)
    serve(monkeypatch, [AT_GATE])
    await client.call("project.refresh", project=project)
    assert (await next_event(watcher, "issues"))["removed"] == ["PRE-2"]
    # Anything sent to the client then would be read before this reply.
    await client.call("project.open", path=str(running.repo))
    while not client.events.empty():
        assert client.events.get_nowait()["type"] != "issues"


async def test_an_action_says_its_question_first_and_checks_again_when_run(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    client, project = await running.opened()
    check = await client.call(
        "action.check", project=project, command="approve", task="PRE-2"
    )
    assert check == {
        "problem": "PRE-2 is not waiting at a gate (Todo)",
        "confirm": None,
    }
    error = await refused(
        client.call("action.run", project=project, command="approve", task="PRE-2")
    )
    assert (error.code, error.message) == (REFUSED, check["problem"])

    check = await client.call(
        "action.check", project=project, command="comment", task="PRE-2", arg="Hi"
    )
    assert check["problem"] is None
    assert "PRE-2" in check["confirm"]

    error = await refused(
        client.call("action.run", project=project, command="comment", task="PRE-2")
    )
    assert (error.code, error.message) == (INVALID_PARAMS, "comment needs a text")

    posted: list[tuple[str, str]] = []

    async def add_comment(api_key: str, target: Issue, body: str) -> None:
        posted.append((target.identifier, body))

    monkeypatch.setattr(tasks_module, "add_comment", add_comment)
    done = await client.call(
        "action.run", project=project, command="comment", task="PRE-2", arg="Hi"
    )
    assert done == {"done": "Commented on PRE-2"}
    # Your own comment, untagged, unlike the console's.
    assert posted == [("PRE-2", "Hi")]

    error = await refused(client.call("action.run", project=project, command="quit"))
    assert (error.code, error.message) == (INVALID_PARAMS, "Not an action: quit")


async def test_the_open_chat_is_shared_by_every_front_end(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    session = FakeSession()

    async def open_task_chat(*args: object) -> FakeSession:
        return session

    monkeypatch.setattr(chat_service_module, "open_task_chat", open_task_chat)
    first, project = await running.opened()
    second = await running.client()
    await first.call("subscribe", project=project)
    await second.call("subscribe", project=project)

    state = await first.call("chat.open", project=project, task="PRE-2")
    assert (state["identifier"], state["state"]) == ("PRE-2", "opening")
    for client in (first, second):
        assert (await next_line(client, "changed"))["chat"]["status"] == "ready"

    await second.call("chat.send", project=project, text="Hello")
    said = await next_line(first, "said")
    assert said["line"] == {"kind": "said", "text": "Hello"}
    await next_line(first, "changed")
    assert session.sent == ["Hello"]

    await first.call("chat.close", project=project)
    assert (await next_line(second, "closed"))["chat"]["open"] is False
    error = await refused(second.call("chat.send", project=project, text="Hi"))
    assert error.message == "No chat is open"


async def test_a_chat_on_a_task_with_no_stage_chat_is_refused(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    verify = issue(4, "Four", "verify")
    serve(monkeypatch, [verify])
    client, project = await running.opened()
    error = await refused(client.call("chat.open", project=project, task="PRE-4"))
    assert error.message == "PRE-4 has no stage chat: ask the console about it"
    error = await refused(client.call("chat.answer", project=project, yes=True))
    assert error.message == "No question is waiting"


async def test_bad_messages_get_the_specs_errors(running: Running) -> None:
    replies = await running.raw(
        "{not json",
        "[]",
        json.dumps({"jsonrpc": "2.0", "method": 1, "id": 7}),
        json.dumps({"jsonrpc": "2.0", "method": "no.such", "id": 8}),
        json.dumps({"jsonrpc": "2.0", "method": "subscribe", "params": [1], "id": 9}),
        # Notifications get nothing back, even when they fail.
        json.dumps({"jsonrpc": "2.0", "method": "no.such"}),
        json.dumps([{"jsonrpc": "2.0", "method": "no.such"}]),
        expect=5,
    )
    codes = sorted((r["id"] or 0, r["error"]["code"]) for r in replies)
    assert codes == [
        (0, PARSE_ERROR),
        (0, INVALID_REQUEST),
        (7, INVALID_REQUEST),
        (8, METHOD_NOT_FOUND),
        (9, INVALID_PARAMS),
    ]


async def test_a_batch_gets_one_reply_per_request(running: Running) -> None:
    batch = [
        {"jsonrpc": "2.0", "method": "no.such", "id": 1},
        {"jsonrpc": "2.0", "method": "no.such"},
        {"foo": "boo"},
        {"jsonrpc": "2.0", "method": "subscribe", "params": {}, "id": 2},
    ]
    [replies] = await running.raw(json.dumps(batch), expect=1)
    assert sorted((r["id"] or 0, r["error"]["code"]) for r in replies) == [
        (0, INVALID_REQUEST),
        (1, METHOD_NOT_FOUND),
        (2, INVALID_PARAMS),
    ]


class StuckWriter:
    """A front end that stopped reading: nothing written ever drains."""

    def __init__(self) -> None:
        self.closed = False

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        await asyncio.Event().wait()

    def close(self) -> None:
        self.closed = True


async def test_a_front_end_that_stops_reading_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_module, "SEND_QUEUE_LIMIT", 2)
    writer = StuckWriter()
    connection = Connection(writer)
    writing = asyncio.create_task(connection.write_all())
    for n in range(4):
        connection.send({"n": n})
        await asyncio.sleep(0)
    assert connection.closed and writer.closed
    writing.cancel()


async def test_work_that_fails_is_told_and_the_daemon_goes_on() -> None:
    failures: list[tuple[str, str]] = []
    spawn = Spawner(lambda group, error: failures.append((group, str(error))))

    async def broken() -> None:
        raise RuntimeError("boom")

    async def forever() -> None:
        await asyncio.Event().wait()

    spawn(forever, "loop", exclusive=True)
    [first] = spawn.groups["loop"]
    spawn(broken, "loop", exclusive=True)
    await asyncio.sleep(0.01)
    assert first.cancelled()
    assert failures == [("loop", "boom")]
    await spawn.close()


def test_the_socket_bananad_binds_is_yours_alone(short_dir: Path) -> None:
    env = {"XDG_RUNTIME_DIR": str(short_dir / "run")}
    listener, bound = listening_socket(env)
    try:
        assert bound == short_dir / "run" / "buildbananas" / "bananad.sock"
        assert stat.S_IMODE(bound.stat().st_mode) == 0o600
        assert stat.S_IMODE(bound.parent.stat().st_mode) == 0o700
        with pytest.raises(OSError, match="already running"):
            listening_socket(env)
    finally:
        listener.close()
    # Left behind by a daemon that died: taken over.
    listening_socket(env)[0].close()


def test_systemd_must_pass_exactly_one_socket() -> None:
    # No runtime folder: a socket systemd passes needs no path.
    env = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "2"}
    with pytest.raises(OSError, match="exactly one socket"):
        listening_socket(env)


def test_the_units_quote_what_systemd_would_expand() -> None:
    unit = service_unit(
        '/home/me/100% "py"/bin/py$thon',
        {"PATH": "/a b/bin:/usr/bin", "XDG_STATE_HOME": "", "HOME": "/home/me"},
    )
    assert (
        'ExecStart="/home/me/100%% \\"py\\"/bin/py$$thon" -m buildbananas.bananad'
        in unit
    )
    assert 'Environment="PATH=/a b/bin:/usr/bin"\n' in unit
    assert "XDG_STATE_HOME" not in unit and "HOME=" not in unit
    assert "Type=exec" in unit
    assert "ListenStream=%t/buildbananas/bananad.sock" in socket_unit()
    assert "SocketMode=0600" in socket_unit()
