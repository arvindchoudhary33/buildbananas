"""The Neovim plugin, run in a headless Neovim against a real bananad.

A scenario script in tests/nvim says what it reached on stdout; the test answers by
pushing events through bananad, and the script checks what the buffers show.
"""

import asyncio
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from bananad_harness import Running
from conftest import issue
from test_chat_service import GOOD_FINAL, FakeSession
from test_tasks import serve

from buildbananas.services import chat_service as chat_service_module
from buildbananas.services.chat import TextChunk, TurnEnded, final_prompt

ROOT = Path(__file__).parent.parent
SCRIPTS = Path(__file__).parent / "nvim"
WAIT = 10

pytestmark = pytest.mark.skipif(shutil.which("nvim") is None, reason="needs nvim")


class Nvim:
    """One headless Neovim running a scenario script."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    async def reached(self, what: str) -> None:
        """Waits until the script says `what`."""
        assert self.process.stdout is not None
        async with asyncio.timeout(WAIT):
            while True:
                line = await self.process.stdout.readline()
                if not line:
                    raise AssertionError(
                        f"nvim ended before {what}: {await self.errors()}"
                    )
                if line.decode().strip() == what:
                    return

    async def heard(self, prefix: str) -> str:
        """Waits for a line that starts with `prefix`; returns the rest of it."""
        assert self.process.stdout is not None
        async with asyncio.timeout(WAIT):
            while True:
                line = await self.process.stdout.readline()
                if not line:
                    raise AssertionError(f"nvim ended before {prefix}")
                text = line.decode().rstrip("\n")
                if text.startswith(prefix):
                    return text.removeprefix(prefix)

    async def errors(self) -> str:
        assert self.process.stderr is not None
        return (await self.process.stderr.read()).decode()

    async def passed(self) -> None:
        async with asyncio.timeout(WAIT):
            code = await self.process.wait()
        assert code == 0, await self.errors()


@pytest.fixture
async def nvim(running: Running, short_dir: Path) -> AsyncIterator[callable]:
    """Starts a scenario in a Neovim whose bananad socket is the test's."""
    runtime = short_dir / "run"
    (runtime / "buildbananas").mkdir(parents=True)
    (runtime / "buildbananas" / "bananad.sock").symlink_to(running.path)
    started: list[asyncio.subprocess.Process] = []

    async def start(script: str) -> Nvim:
        process = await asyncio.create_subprocess_exec(
            "nvim",
            "--headless",
            "--clean",
            "--cmd",
            f"set runtimepath^={ROOT / 'nvim'}",
            "--cmd",
            f"lua package.path = '{SCRIPTS}/?.lua;' .. package.path",
            "-c",
            f"cd {running.repo}",
            "-l",
            str(SCRIPTS / script),
            env={**os.environ, "XDG_RUNTIME_DIR": str(runtime)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        started.append(process)
        return Nvim(process)

    yield start
    for process in started:
        if process.returncode is None:
            process.kill()
            await process.wait()


def chats_of(running: Running):
    return next(iter(running.daemon.projects.values())).chats


class WatchedSession(FakeSession):
    def __init__(self) -> None:
        super().__init__()
        self.heard = asyncio.Event()

    async def send(self, text: str) -> None:
        await super().send(text)
        self.heard.set()


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> WatchedSession:
    """Every chat bananad opens is this fake one."""
    fake = WatchedSession()

    async def open_chat(*args: object) -> FakeSession:
        return fake

    monkeypatch.setattr(chat_service_module, "open_task_chat", open_chat)
    monkeypatch.setattr(chat_service_module, "open_console", open_chat)
    return fake


async def test_a_reply_streams_into_the_chat_buffer(
    session: WatchedSession, running: Running, nvim
) -> None:
    await running.opened()
    scenario = await nvim("chat_streams.lua")

    await scenario.reached("opened")
    chats = chats_of(running)
    chats.deliver(chats.generation, TextChunk("Hi, "))
    chats.deliver(chats.generation, TextChunk("there."))

    await scenario.reached("streamed")
    await scenario.passed()


async def test_the_console_opens_and_takes_a_message(
    session: WatchedSession, running: Running, nvim
) -> None:
    await running.opened()
    scenario = await nvim("console_chat.lua")

    await scenario.reached("sent")
    await scenario.reached("shown")
    await scenario.passed()
    assert session.sent == ["Hello console"]
    assert chats_of(running).console


async def test_clarify_opens_a_fresh_console_that_talks_the_idea_through(
    session: WatchedSession, running: Running, nvim
) -> None:
    await running.opened()
    scenario = await nvim("clarify.lua")

    await scenario.reached("opened")
    await asyncio.wait_for(session.heard.wait(), WAIT)
    await scenario.passed()
    assert "My idea: make it faster" in session.sent[0]
    assert chats_of(running).console


async def test_a_question_the_console_asks_is_answered_from_a_prompt(
    session: WatchedSession, running: Running, nvim
) -> None:
    await running.opened()
    scenario = await nvim("console_question.lua")

    await scenario.reached("opened")
    chats = chats_of(running)
    first = asyncio.create_task(chats.ask("Create a task", "Create PRE-9?"))
    await scenario.reached("prompt: Create a task: Create PRE-9?")
    assert await asyncio.wait_for(first, WAIT) is True
    second = asyncio.create_task(chats.ask("Close a task", "Close PRE-2?"))
    await scenario.reached("prompt: Close a task: Close PRE-2?")
    assert await asyncio.wait_for(second, WAIT) is False
    chats.note("both answered")
    await scenario.passed()


async def test_the_final_is_asked_for_checked_and_posted_after_a_yes(
    monkeypatch: pytest.MonkeyPatch, session: WatchedSession, running: Running, nvim
) -> None:
    await running.opened()
    chats = chats_of(running)
    posted = asyncio.Event()
    monkeypatch.setattr(chats, "post", posted.set)
    scenario = await nvim("final_and_post.lua")

    await scenario.reached("asked")
    await asyncio.wait_for(session.heard.wait(), WAIT)
    assert session.sent == [final_prompt("design")]
    chats.deliver(chats.generation, TextChunk(GOOD_FINAL))
    chats.deliver(chats.generation, TurnEnded(False, None, 0.1))
    await scenario.reached("ready")
    question = await scenario.heard("prompt: ")
    assert "PRE-2" in question and "handoff" in question
    await asyncio.wait_for(posted.wait(), WAIT)
    chats.note("posting seen")
    await scenario.passed()


async def test_a_task_with_no_stage_chat_opens_the_console_about_it(
    monkeypatch: pytest.MonkeyPatch, session: WatchedSession, running: Running, nvim
) -> None:
    serve(monkeypatch, [issue(4, "Four", "verify")])
    await running.opened()
    scenario = await nvim("no_stage_chat.lua")

    await scenario.reached("prefilled")
    await scenario.passed()
    assert chats_of(running).console
