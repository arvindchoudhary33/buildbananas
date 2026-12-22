"""bb against a real bananad: what it prints, asks and does."""

import asyncio
import contextlib
import io
import json
from pathlib import Path
from typing import Any

import pytest
from bananad_harness import WAIT, Running
from test_chat_service import FakeSession

from buildbananas.bb import (
    NOT_RUNNING,
    Io,
    Refused,
    connect_and_run,
    parser,
    run,
    waybar_line,
)
from buildbananas.core.models import Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import chat_service as chat_service_module
from buildbananas.services import tasks as tasks_module
from buildbananas.services.chat import TextChunk, TurnEnded


class Screen(io.StringIO):
    """What bb printed, which a test can wait for."""

    def __init__(self) -> None:
        super().__init__()
        self.written = asyncio.Event()

    def write(self, text: str) -> int:
        self.written.set()
        return super().write(text)

    async def shows(self, text: str) -> None:
        async with asyncio.timeout(WAIT):
            while text not in self.getvalue():
                self.written.clear()
                await self.written.wait()


class Terminal:
    def __init__(self, interactive: bool = True) -> None:
        self.screen = Screen()
        self.errors = io.StringIO()
        # What the user types; None is Ctrl-D.
        self.typed: asyncio.Queue[str | None] = asyncio.Queue()
        self.io = Io(self.screen, self.errors, self.typed.get, interactive)

    def type(self, *lines: str | None) -> None:
        for line in lines:
            self.typed.put_nowait(line)


async def bb(running: Running, terminal: Terminal, *words: str) -> int:
    args = parser().parse_args(["-C", str(running.repo), *words])
    client = await running.client()
    return await run(args, terminal.io, client)


async def test_status_shows_what_waits_for_you_first(running: Running) -> None:
    terminal = Terminal()
    assert await bb(running, terminal, "status") == 0
    lines = terminal.screen.getvalue().splitlines()
    assert lines[0] == "repo · Agent Workflow Harness"
    assert lines[2:] == [
        "In Review (1)",
        "  PRE-3     design  Three",
        "",
        "Todo (1)",
        "  PRE-2     design  Two",
    ]


def test_the_waybar_line_counts_what_waits_for_you_across_projects() -> None:
    def project(name: str, waiting: int, failed: int) -> dict[str, Any]:
        return {"name": name, "counts": {"waiting": waiting, "failed": failed}}

    line = json.loads(
        waybar_line(
            [
                project("a", 2, 0),
                project("b", 0, 1),
                project("quiet", 0, 0),
                {"name": "broken", "counts": None},
            ]
        )
    )
    assert line == {
        "text": "3",
        "class": "failed",
        "tooltip": "a: 2 waiting\rb: 1 failed",
    }
    assert json.loads(waybar_line([project("quiet", 0, 0)])) == {
        "text": "",
        "class": "idle",
        "tooltip": "",
    }


async def test_waybar_prints_a_line_when_what_waits_for_you_changes(
    running: Running,
) -> None:
    await running.opened()
    terminal = Terminal()
    following = asyncio.create_task(bb(running, terminal, "waybar"))
    await terminal.screen.shows('"class": "waiting"')
    assert json.loads(terminal.screen.getvalue().splitlines()[-1])["tooltip"] == (
        "repo: 1 waiting"
    )
    following.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await following


async def test_status_of_a_task_shows_its_handoff_and_what_came_after(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    comments = [
        Comment("bot", "**[designer]**\n\nThe plan.", "2026-12-01T10:00:00Z"),
        Comment("me", "Use the cache.", "2026-12-01T11:00:00Z"),
    ]

    async def fetch_comments(api_key: str, target: Issue) -> list[Comment]:
        return comments

    monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)
    terminal = Terminal()
    assert await bb(running, terminal, "status", "pre-3") == 0
    shown = terminal.screen.getvalue()
    assert shown.startswith("PRE-3  Three\nIn Review · design\n")
    assert "── Latest handoff ──\n**[designer]**\n\nThe plan." in shown
    assert "── me, 2026-12-01T11:00:00Z ──\nUse the cache." in shown


async def test_new_creates_a_task_with_its_description(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    created: list[tuple[str, str]] = []

    async def create_issue(
        api_key: str, workflow: Workflow, title: str, description: str = ""
    ) -> str:
        created.append((title, description))
        return "PRE-9"

    monkeypatch.setattr(tasks_module, "create_issue", create_issue)
    terminal = Terminal(interactive=False)
    code = await bb(
        running, terminal, "new", "-y", "Fix", "the", "board", "-d", "It is slow."
    )
    assert code == 0
    assert created == [("Fix the board", "It is slow.")]
    assert terminal.screen.getvalue() == "Created PRE-9: Fix the board\n"


async def test_a_write_asks_first_and_no_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    posted: list[str] = []

    async def add_comment(api_key: str, target: Issue, body: str) -> None:
        posted.append(body)

    monkeypatch.setattr(tasks_module, "add_comment", add_comment)
    terminal = Terminal()
    terminal.type("n")
    assert await bb(running, terminal, "comment", "PRE-2", "Use", "the", "cache") == 1
    assert terminal.screen.getvalue().endswith("[y/N] Cancelled.\n")
    assert posted == []

    terminal.type("y")
    assert await bb(running, terminal, "comment", "PRE-2", "Use", "the", "cache") == 0
    assert posted == ["Use the cache"]


async def test_with_no_one_to_ask_a_write_needs_yes(running: Running) -> None:
    with pytest.raises(Refused, match="No one to ask: pass -y to answer yes"):
        await bb(running, Terminal(interactive=False), "close", "PRE-2")


async def test_an_action_that_cannot_run_says_why(running: Running) -> None:
    with pytest.raises(Refused, match=r"^PRE-2 is not waiting at a gate \(Todo\)$"):
        await bb(running, Terminal(), "approve", "-y", "PRE-2")


class Session(FakeSession):
    def __init__(self) -> None:
        super().__init__()
        self.got = asyncio.Event()

    async def send(self, text: str) -> None:
        await super().send(text)
        self.got.set()


def fake_session(monkeypatch: pytest.MonkeyPatch, opener: str) -> Session:
    session = Session()

    async def open_session(*args: Any) -> Session:
        return session

    monkeypatch.setattr(chat_service_module, opener, open_session)
    return session


def reply(running: Running, text: str) -> None:
    chats = next(iter(running.daemon.projects.values())).chats
    chats.deliver(chats.generation, TextChunk(text))
    chats.deliver(chats.generation, TurnEnded(False, None, 0.1))


async def test_a_chat_streams_replies_and_stays_open_when_you_leave(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    session = fake_session(monkeypatch, "open_task_chat")
    terminal = Terminal()
    chatting = asyncio.create_task(bb(running, terminal, "chat", "PRE-2"))
    await terminal.screen.shows("Talking to the design chat on PRE-2.")
    await wait_until_open(running)

    terminal.type("Why a \\", "cache?")
    await asyncio.wait_for(session.got.wait(), WAIT)
    assert session.sent == ["Why a \ncache?"]
    reply(running, "Because the board is slow.")
    await terminal.screen.shows("Because the board is slow.\n")

    terminal.type(None)
    assert await chatting == 0
    assert "Left PRE-2; the chat stays open in bananad." in terminal.screen.getvalue()
    # Your own message is not echoed back.
    assert "> Why a" not in terminal.screen.getvalue()
    assert next(iter(running.daemon.projects.values())).chats.identifier == "PRE-2"


async def test_joining_an_open_chat_shows_what_it_said_so_far(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    session = fake_session(monkeypatch, "open_task_chat")
    first = Terminal()
    chatting = asyncio.create_task(bb(running, first, "chat", "PRE-2"))
    await first.screen.shows("Talking to the design chat on PRE-2.")
    await wait_until_open(running)
    first.type("Why a cache?")
    await asyncio.wait_for(session.got.wait(), WAIT)
    reply(running, "Because the board is slow.")
    await first.screen.shows("Because the board is slow.\n")
    first.type(None)
    assert await chatting == 0

    second = Terminal()
    joining = asyncio.create_task(bb(running, second, "chat", "PRE-2"))
    await second.screen.shows("Because the board is slow.\n")
    second.type(None)
    assert await joining == 0
    shown = second.screen.getvalue()
    assert shown.index("Talking to the design chat") < shown.index("> Why a cache?")


async def wait_until_open(running: Running) -> None:
    project = next(iter(running.daemon.projects.values()))
    opened = asyncio.Event()

    def heard(generation: int, line: object) -> None:
        if project.chats.status() == "ready":
            opened.set()

    unsubscribe = project.chats.subscribe(heard)
    heard(0, None)
    await asyncio.wait_for(opened.wait(), WAIT)
    unsubscribe()


async def test_clarify_talks_the_idea_through_and_asks_before_creating(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    session = fake_session(monkeypatch, "open_console")
    terminal = Terminal()
    clarifying = asyncio.create_task(
        bb(running, terminal, "new", "--clarify", "the", "board", "is", "slow")
    )
    await terminal.screen.shows("Talking to the console.")
    await wait_until_open(running)
    await asyncio.wait_for(session.got.wait(), WAIT)
    [first] = session.sent
    assert first.startswith("I have an idea for a new task. Before creating anything")
    assert first.endswith("My idea: the board is slow")

    # The console's new_task asks before it writes, as its tool would.
    chats = next(iter(running.daemon.projects.values())).chats
    answer = asyncio.create_task(chats.ask("New task", 'Create "Faster board"?'))
    await terminal.screen.shows('New task: Create "Faster board"? [y/N] ')
    terminal.type("y")
    assert await asyncio.wait_for(answer, WAIT) is True

    terminal.type(None)
    assert await clarifying == 0


async def test_a_chat_needs_a_terminal(running: Running) -> None:
    with pytest.raises(Refused, match="A chat needs a terminal to type in"):
        await bb(running, Terminal(interactive=False), "console")


async def test_bb_says_how_to_start_bananad_when_it_is_not_running(
    monkeypatch: pytest.MonkeyPatch,
    short_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short_dir))
    args = parser().parse_args(["status"])
    assert await connect_and_run(args) == 1
    assert capsys.readouterr().err == f"{NOT_RUNNING}\n"
