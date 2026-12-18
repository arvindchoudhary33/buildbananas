"""The open chat on its own: no Textual, so a chat can outlive any front end."""

import asyncio
from pathlib import Path

import pytest
from conftest import issue
from test_tasks import Spawned, service

from buildbananas.services import chat_service as chat_service_module
from buildbananas.services.chat import (
    CHANGES_SECTION,
    Notice,
    TextChunk,
    ToolCall,
    TurnEnded,
    final_prompt,
)
from buildbananas.services.chat_service import ChatService, FinalReady, Line, Said
from buildbananas.services.runner import DESIGN_SECTIONS

TASK = issue(2, "Two", "design")
GOOD_FINAL = "\n\n".join(
    f"## {section}\n\nText." for section in (*DESIGN_SECTIONS, CHANGES_SECTION)
)


class FakeSession:
    open = True
    cost_usd = 0.0
    context_tokens = 0

    def __init__(self) -> None:
        self.busy = False
        self.sent: list[str] = []
        self.closed = False

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def interrupt(self) -> bool:
        return True

    async def close(self) -> None:
        self.closed = True


class Opened:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.session = FakeSession()

        async def open_task_chat(*args: object) -> FakeSession:
            return self.session

        monkeypatch.setattr(chat_service_module, "open_task_chat", open_task_chat)
        self.spawned = Spawned()
        tasks = service(tmp_path, self.spawned, repo=str(tmp_path))
        tasks.store.set_comments(TASK.identifier, [])
        self.chats = ChatService(tasks, None)
        self.lines: list[Line] = []
        self.chats.subscribe(lambda _, line: self.lines.append(line))

    async def open(self) -> None:
        self.chats.open_task(TASK, steering=False)
        await self.spawned.run_all()
        assert self.chats.status() == "ready"

    def reply(self, text: str, generation: int | None = None) -> None:
        generation = self.chats.generation if generation is None else generation
        self.chats.deliver(generation, TextChunk(text))
        self.chats.deliver(generation, TurnEnded(False, None, 0.1))


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Opened:
    return Opened(monkeypatch, tmp_path)


async def test_a_final_that_passes_its_check_is_ready_until_anything_is_sent(
    opened: Opened,
) -> None:
    await opened.open()
    chats = opened.chats
    assert chats.ask_for_final() is None
    await opened.spawned.run_all()
    assert opened.session.sent == [final_prompt("design")]
    opened.reply(GOOD_FINAL)
    assert chats.final == GOOD_FINAL
    assert FinalReady() in opened.lines

    assert chats.send("One more thing") is None
    assert chats.final is None
    assert opened.lines[-1] == Said("One more thing")


async def test_a_final_missing_a_section_is_not_kept(opened: Opened) -> None:
    await opened.open()
    chats = opened.chats
    chats.ask_for_final()
    opened.reply("## Approach\n\nText.")
    assert chats.final is None
    assert FinalReady() not in opened.lines
    notes = [line.text for line in opened.lines if isinstance(line, Notice)]
    assert notes[-1].startswith("Not posted: the reply is missing ## Files to change")


async def test_lines_from_a_replaced_chat_are_dropped(opened: Opened) -> None:
    await opened.open()
    chats = opened.chats
    old = chats.generation
    chats.close()
    await opened.open()
    opened.reply("Late reply", generation=old)
    assert TextChunk("Late reply") not in opened.lines
    assert chats.last_reply == ""


async def test_the_transcript_holds_what_the_open_chat_showed(
    opened: Opened,
) -> None:
    await opened.open()
    chats = opened.chats
    assert chats.send("Hello") is None
    await opened.spawned.run_all()
    generation = chats.generation
    chats.deliver(generation, TextChunk("Hi, "))
    chats.deliver(generation, TextChunk("there."))
    chats.deliver(generation, ToolCall("Read", "app.py"))
    chats.deliver(generation, TextChunk("Done."))
    chats.deliver(generation, TurnEnded(False, None, 0.1))
    assert chats.transcript == [
        Said("Hello"),
        TextChunk("Hi, there."),
        ToolCall("Read", "app.py"),
        TextChunk("Done."),
        TurnEnded(False, None, 0.1),
    ]

    chats.close()
    assert chats.transcript == []
    await opened.open()
    assert chats.transcript == []


async def test_closing_ends_the_session_and_says_no_to_waiting_questions(
    opened: Opened,
) -> None:
    await opened.open()
    chats = opened.chats
    answer = asyncio.create_task(chats.ask("Write the config", "Write it?"))
    await asyncio.sleep(0)
    assert len(chats.questions) == 1
    chats.close()
    assert await answer is False
    assert chats.status() == "closed"
    await opened.spawned.run_all()
    assert opened.session.closed
