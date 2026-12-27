"""A real bananad on a socket for tests, with the client front ends use.

Loaded as a plugin by conftest, so its fixtures reach every test module.
"""

import asyncio
import json
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import DISCUSSION, SAMPLE, issue
from test_tasks import serve, serve_jobs

from buildbananas.bananad import server as server_module
from buildbananas.bananad.client import Client
from buildbananas.bananad.protocol import LINE_LIMIT, METHOD_NOT_FOUND
from buildbananas.bananad.server import Daemon, Project
from buildbananas.core.models import Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import tasks as tasks_module
from buildbananas.services.config import config_path, write_config
from buildbananas.ui.app import BuildBananasApp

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


def link(repo: Path) -> None:
    """Give the repo a config.toml, as a repo set up for Linear has; without
    one it is unlinked and shows no tasks."""
    if not config_path(str(repo)).exists():
        write_config(str(repo), Workflow(team="Pre"))


@pytest.fixture
async def running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, short_dir: Path
) -> AsyncIterator[Running]:
    repo = tmp_path / "repo"
    repo.mkdir()
    link(repo)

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


def state_root(tmp_path: Path) -> Path:
    """Where a test's bananad keeps its jobs, and its app its view."""
    return tmp_path / "state"


class InProcess(Client):
    """A client of a bananad started in the app's own loop; closing it stops that
    bananad, as the app's loop ends with the app."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        daemon: Daemon,
        server: asyncio.Server,
        folder: Path,
    ) -> None:
        super().__init__(reader, writer)
        self.daemon = daemon
        self.server = server
        self.folder = folder

    async def close(self) -> None:
        await super().close()
        self.server.close()
        await self.daemon.close()
        await self.server.wait_closed()
        shutil.rmtree(self.folder, ignore_errors=True)


@pytest.fixture
def make_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The TUI on a real bananad, which starts once the app connects."""
    repo = tmp_path / "repo"
    repo.mkdir()

    async def main_worktree(folder: str) -> str | None:
        return str(repo)

    # bananad's environment, which `make` may add settings to.
    env = {"LINEAR_API_KEY": "key"}

    async def connect() -> Client:
        daemon = Daemon(
            env,
            tmp_path / "env",
            state_root=state_root(tmp_path),
            cache_root=tmp_path / "cache",
        )
        # A socket's path must fit in 108 bytes, which tmp_path may not.
        folder = Path(tempfile.mkdtemp(prefix="bb-"))
        path = folder / "bananad.sock"
        server = await asyncio.start_unix_server(
            daemon.connected, path=str(path), limit=LINE_LIMIT
        )
        reader, writer = await asyncio.open_unix_connection(str(path), limit=LINE_LIMIT)
        return InProcess(reader, writer, daemon, server, folder)

    def make(
        keymap: str | None = None,
        issues: Sequence[Issue] = SAMPLE,
        settings: dict[str, str] | None = None,
        start: bool = True,
        linked: bool = True,
    ) -> BuildBananasApp:
        """`start`: on the repo's board, or else on the list of every project.
        `linked`: the repo has a config.toml, as a repo set up for Linear does."""
        if linked:
            link(repo)

        async def fetch_issues(
            api_key: str, project: str, team: str | None
        ) -> list[Issue]:
            return list(issues)

        async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
            return list(DISCUSSION.get(issue.identifier, []))

        env.update(settings or {})
        monkeypatch.setattr(server_module, "main_worktree", main_worktree)
        monkeypatch.setattr(tasks_module, "fetch_issues", fetch_issues)
        monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)
        path = tmp_path / "keymap.toml"
        if keymap is not None:
            path.write_text(keymap, encoding="utf-8")
        return BuildBananasApp(
            str(repo) if start else None,
            connect,
            keymap_path=path,
            state_root=state_root(tmp_path),
        )

    return make


def served(app: BuildBananasApp) -> Project:
    """The project the app shows, in the bananad it started."""
    client = app.session.client
    screen = app.project_screen
    assert isinstance(client, InProcess) and screen and screen.project.key is not None
    return client.daemon.projects[screen.project.key]
