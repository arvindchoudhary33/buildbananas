"""A real bananad on a socket for tests, with the client front ends use.

Loaded as a plugin by conftest, so its fixtures reach every test module.
"""

import asyncio
import json
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import issue
from test_tasks import serve, serve_jobs

from buildbananas.bananad import server as server_module
from buildbananas.bananad.client import Client
from buildbananas.bananad.protocol import LINE_LIMIT, METHOD_NOT_FOUND
from buildbananas.bananad.server import Daemon
from buildbananas.core.models import Comment, Issue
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
