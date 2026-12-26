import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    SessionMessage,
    TextBlock,
)
from conftest import WAIT_LIMIT, issue
from sdk_fakes import FakeClient, result, text, tool, usage

from buildbananas.core.jobs import JobState
from buildbananas.core.models import Comment
from buildbananas.core.settings import SettingsError, read_settings
from buildbananas.services import chat as chat_module
from buildbananas.services.chat import (
    CHAT_CONTINUATION,
    CHAT_HANDOFF,
    ChatClosed,
    ChatError,
    ChatEvent,
    ChatSession,
    ChatSetup,
    ChatStart,
    History,
    Notice,
    TextChunk,
    ToolCall,
    TurnEnded,
    chat_context,
    chat_options,
    chat_start,
    final_problem,
    final_prompt,
    open_task_chat,
    read_history,
)
from buildbananas.services.guides import write_guide
from buildbananas.services.worktree import Worktree
from buildbananas.state.chat_files import (
    ChatRecord,
    chat_path,
    load_chat,
    save_chat,
)

SETUP = ChatSetup(cwd="/repo", tools=("Read",), allowed=(), budget_usd=2.0)


class Chat:
    def __init__(self) -> None:
        self.events: list[ChatEvent] = []
        self.saved: list[tuple[str, float, float]] = []
        self.clients: list[FakeClient] = []
        self.changed = asyncio.Event()

    def record(self, event: ChatEvent) -> None:
        self.events.append(event)
        self.changed.set()

    def factory(self, options: ClaudeAgentOptions) -> FakeClient:
        client = FakeClient(options)
        self.clients.append(client)
        return client

    @property
    def client(self) -> FakeClient:
        return self.clients[-1]

    async def open(self, setup: ChatSetup = SETUP) -> ChatSession:
        session = ChatSession(
            setup,
            self.record,
            lambda session_id, total, spent: self.saved.append(
                (session_id, total, spent)
            ),
            self.factory,
        )
        await session.start()
        return session

    async def wait(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(WAIT_LIMIT):
            while not condition():
                self.changed.clear()
                await self.changed.wait()

    async def wait_turns(self, count: int) -> list[TurnEnded]:
        await self.wait(lambda: len(self.turns) >= count)
        return self.turns

    @property
    def turns(self) -> list[TurnEnded]:
        return [e for e in self.events if isinstance(e, TurnEnded)]


@pytest.fixture
def chat() -> Chat:
    return Chat()


def test_options_match_the_stage_limits() -> None:
    setup = ChatSetup(
        cwd="/wt",
        tools=("Read", "Edit"),
        allowed=("Edit",),
        budget_usd=5.0,
        resume="stage-1",
        fork=True,
        context="seed",
    )
    options = chat_options(setup)
    assert options.tools == ["Read", "Edit"]
    assert options.allowed_tools == ["Edit"]
    assert options.permission_mode == "dontAsk"
    assert options.strict_mcp_config
    assert options.extra_args == {"restricted": None, "disable-slash-commands": None}
    assert (options.resume, options.fork_session) == ("stage-1", True)
    assert (options.max_budget_usd, options.cwd) == (5.0, "/wt")
    assert options.include_partial_messages
    assert options.system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "append": "seed",
    }
    assert options.env == {
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "383000",
    }


def test_a_task_chat_posts_its_compaction_summary_but_the_console_does_not() -> None:
    task = json.loads(chat_options(replace(SETUP, identifier="PRE-1")).settings or "")
    console = json.loads(chat_options(SETUP).settings or "")
    assert set(task["hooks"]) == {"PreCompact", "PostCompact"}
    post = task["hooks"]["PostCompact"][0]["hooks"][0]["command"]
    assert post.endswith("post-compact PRE-1 chat")
    assert set(console["hooks"]) == {"PreCompact"}


def test_options_without_context_keep_the_default_prompt() -> None:
    assert chat_options(SETUP).system_prompt == {
        "type": "preset",
        "preset": "claude_code",
    }


async def test_a_turn_streams_text_and_tools_then_ends(chat: Chat) -> None:
    session = await chat.open()
    await session.send("why this approach?")
    assert session.busy
    chat.client.push(
        text("Because "),
        tool("Read", {"file_path": "src/app.py"}),
        AssistantMessage(content=[TextBlock("ignored: streamed already")], model="m"),
        text("it is simpler."),
        result(0.25),
    )
    turns = await chat.wait_turns(1)
    assert chat.client.sent == ["why this approach?"]
    assert chat.events[:3] == [
        TextChunk("Because "),
        ToolCall("Read", "src/app.py"),
        TextChunk("it is simpler."),
    ]
    assert turns == [TurnEnded(stopped=False, error=None, cost_usd=0.25)]
    assert not session.busy
    assert session.session_id == "chat-1"
    assert chat.saved == [("chat-1", 0.25, 0.25)]
    await session.close()


async def test_subagent_tool_calls_are_not_shown(chat: Chat) -> None:
    session = await chat.open()
    await session.send("look around")
    chat.client.push(tool("Grep", {"pattern": "x"}, parent="agent-call"), result(0.1))
    await chat.wait_turns(1)
    assert not [e for e in chat.events if isinstance(e, ToolCall)]
    await session.close()


async def test_context_follows_the_chats_own_requests(chat: Chat) -> None:
    session = await chat.open()
    assert session.context_tokens == 0
    await session.send("look around")
    chat.client.push(
        tool("Read", {"file_path": "a.py"}, usage=usage(3, 210_000, 500)),
        tool("Grep", {"pattern": "x"}, parent="agent-call", usage=usage(1, 9_000, 0)),
        result(0.1),
    )
    await chat.wait_turns(1)
    assert session.context_tokens == 210_503
    await session.close()


async def fill_context(chat: Chat, session: ChatSession) -> None:
    await session.send("one")
    chat.client.push(
        tool("Read", {"file_path": "a.py"}, usage=usage(1, 300_000, 0)), result(0.5)
    )
    await chat.wait_turns(1)


async def test_a_full_chat_hands_off_before_the_next_message(chat: Chat) -> None:
    session = await chat.open(replace(SETUP, fresh_context="the task"))
    await fill_context(chat, session)
    first = chat.client
    sending = asyncio.create_task(session.send("two"))
    await chat.wait(lambda: first.sent == ["one", CHAT_HANDOFF])
    assert session.busy
    first.push(text("Handing off."), result(0.7, result="handoff: half done"))
    await sending
    fresh = chat.client
    assert fresh is not first and first.disconnected
    assert fresh.sent == ["two"]
    assert fresh.options.resume is None
    assert fresh.options.system_prompt["append"] == (
        f"the task{CHAT_CONTINUATION}handoff: half done"
    )
    assert session.context_tokens == 0
    # The handoff stays out of the transcript; only a notice says it happened.
    assert not [e for e in chat.events if isinstance(e, TextChunk)]
    assert (
        Notice(
            "This chat reached 300k context, so it continues in a fresh session from a handoff."
        )
        in chat.events
    )
    fresh.push(result(0.1))
    turns = await chat.wait_turns(2)
    assert turns[-1].cost_usd == pytest.approx(0.8)
    assert not [e for e in chat.events if isinstance(e, ChatClosed)]
    await session.close()


async def test_a_failed_handoff_keeps_the_session(chat: Chat) -> None:
    session = await chat.open()
    await fill_context(chat, session)
    sending = asyncio.create_task(session.send("two"))
    await chat.wait(lambda: chat.client.sent == ["one", CHAT_HANDOFF])
    chat.client.push(result(0.6, subtype="error_max_turns", is_error=True))
    await sending
    assert len(chat.clients) == 1
    assert chat.client.sent == ["one", CHAT_HANDOFF, "two"]
    assert Notice("Could not hand off, so this session goes on.") in chat.events
    await session.close()


async def test_a_message_sent_mid_turn_steers_the_same_turn(chat: Chat) -> None:
    session = await chat.open()
    await session.send("rename the file")
    chat.client.push(tool("Read", {"file_path": "a.py"}))
    await chat.wait(lambda: len(chat.events) == 1)
    await session.send("and keep the old name as an alias")
    assert session.busy
    chat.client.push(result(0.3))
    await chat.wait_turns(1)
    assert chat.client.sent == ["rename the file", "and keep the old name as an alias"]
    assert len(chat.turns) == 1
    assert not session.busy
    await session.close()


async def test_cost_counts_only_what_this_chat_spent(chat: Chat) -> None:
    session = await chat.open(ChatSetup("/r", ("Read",), (), 2.0, baseline_usd=1.5))
    assert session.cost_usd == 0.0
    await session.send("one")
    chat.client.push(result(1.75))
    await session.send("two")
    chat.client.push(result(2.0))
    turns = await chat.wait_turns(2)
    assert [t.cost_usd for t in turns] == [0.25, 0.5]
    assert chat.saved[-1] == ("chat-1", 2.0, 0.5)
    await session.close()


async def test_cost_adds_what_the_chat_spent_before(chat: Chat) -> None:
    setup = ChatSetup("/r", ("Read",), (), 2.0, baseline_usd=1.5, spent_usd=0.4)
    session = await chat.open(setup)
    assert session.cost_usd == 0.4
    await session.send("one")
    chat.client.push(result(1.75))
    turns = await chat.wait_turns(1)
    assert turns[0].cost_usd == pytest.approx(0.65)
    assert chat.saved == [("chat-1", 1.75, pytest.approx(0.65))]
    await session.close()


async def test_unrestored_totals_count_from_zero(chat: Chat) -> None:
    session = await chat.open(ChatSetup("/r", ("Read",), (), 2.0, baseline_usd=1.5))
    await session.send("one")
    chat.client.push(result(0.2))
    turns = await chat.wait_turns(1)
    assert turns[0].cost_usd == 0.2
    await session.close()


async def test_a_zeroed_total_never_lowers_the_cost(chat: Chat) -> None:
    session = await chat.open()
    await session.send("one")
    chat.client.push(result(0.4))
    await session.send("two")
    chat.client.push(result(0.0, subtype="error_during_execution", is_error=True))
    turns = await chat.wait_turns(2)
    assert turns[1].cost_usd == 0.4
    await session.close()


async def test_interrupt_marks_the_turn_stopped(chat: Chat) -> None:
    session = await chat.open()
    assert not await session.interrupt()
    await session.send("write it all again")
    assert await session.interrupt()
    assert chat.client.interrupts == 1
    chat.client.push(result(0.1, terminal_reason="aborted_streaming"))
    turns = await chat.wait_turns(1)
    assert turns == [TurnEnded(stopped=True, error=None, cost_usd=0.1)]
    assert not await session.interrupt()
    await session.close()


@pytest.mark.parametrize(
    ("message", "error"),
    [
        (
            result(2.1, subtype="error_max_budget_usd", is_error=True),
            "the chat budget is used up",
        ),
        (
            result(0.1, subtype="error_max_turns", is_error=True, errors=["max turns"]),
            "max turns",
        ),
        (
            result(0.1, subtype="error_during_execution", is_error=True),
            "error_during_execution",
        ),
        (
            result(0.1, is_error=True, result="API Error: 529 overloaded"),
            "API Error: 529 overloaded",
        ),
    ],
)
async def test_failed_turns_say_why(
    chat: Chat, message: ResultMessage, error: str
) -> None:
    session = await chat.open()
    await session.send("go")
    chat.client.push(message)
    turns = await chat.wait_turns(1)
    assert turns[0].error == error
    assert not turns[0].stopped
    assert session.open
    await session.close()


async def test_a_dead_stream_closes_the_chat(chat: Chat) -> None:
    session = await chat.open()
    await session.send("go")
    chat.client.push(Exception("Command failed with exit code 1"))
    await chat.wait(lambda: bool(chat.events))
    assert chat.events == [ChatClosed("Command failed with exit code 1")]
    assert not session.open
    assert not session.busy
    with pytest.raises(ChatError):
        await session.send("again")
    await session.close()
    assert chat.client.disconnected


async def test_claude_exiting_closes_the_chat(chat: Chat) -> None:
    session = await chat.open()
    chat.client.push(None)
    await chat.wait(lambda: bool(chat.events))
    assert chat.events == [ChatClosed("Claude exited")]
    await session.close()


async def test_close_disconnects_quietly(chat: Chat) -> None:
    session = await chat.open()
    await session.send("go")
    await session.close()
    assert chat.client.disconnected
    assert chat.events == []
    assert not session.open
    with pytest.raises(ChatError):
        await session.send("again")
    await session.close()


async def test_blank_messages_are_not_sent(chat: Chat) -> None:
    session = await chat.open()
    await session.send("  \n ")
    assert chat.client.sent == []
    assert not session.busy
    await session.close()


async def test_a_failed_connect_is_a_chat_error() -> None:
    class Broken(FakeClient):
        async def connect(self) -> None:
            raise OSError("no claude")

    session = ChatSession(SETUP, lambda e: None, client_factory=Broken)
    with pytest.raises(ChatError, match="no claude"):
        await session.start()
    assert not session.open


def job(state: str = "done", session_id: str | None = "stage-1") -> JobState:
    return JobState(
        "PRE-1", "design", state, 1, 0.0, session_id=session_id, cost_usd=0.8
    )


@pytest.mark.parametrize(
    ("record", "job_state", "expected"),
    [
        (None, None, ChatStart(None, False, None, 0.0)),
        (None, job(), ChatStart("stage-1", True, "stage-1", 0.8)),
        (None, job("failed"), ChatStart(None, False, None, 0.0)),
        (None, job(session_id=None), ChatStart(None, False, None, 0.0)),
        (
            ChatRecord("chat-1", "stage-1", 1.2, 0.4),
            job(),
            ChatStart("chat-1", False, "stage-1", 1.2, 0.4),
        ),
        # A newer finished run replaced the output the chat was about.
        (
            ChatRecord("chat-1", "stage-0", 1.2, 0.4),
            job(),
            ChatStart("stage-1", True, "stage-1", 0.8),
        ),
        (
            ChatRecord("chat-1", None, 0.3, 0.3),
            job(),
            ChatStart("stage-1", True, "stage-1", 0.8),
        ),
        # A rerun that failed or is still going leaves the chat as it was.
        (
            ChatRecord("chat-1", "stage-0", 1.2, 0.4),
            job("failed", "stage-2"),
            ChatStart("chat-1", False, "stage-0", 1.2, 0.4),
        ),
        (
            ChatRecord("chat-1", None, 0.3, 0.3),
            None,
            ChatStart("chat-1", False, None, 0.3, 0.3),
        ),
    ],
)
def test_chat_start(
    record: ChatRecord | None, job_state: JobState | None, expected: ChatStart
) -> None:
    assert chat_start(record, job_state, "design") == expected


def test_a_job_of_another_stage_is_not_forked() -> None:
    build_job = JobState("PRE-1", "build", "done", 1, 0.0, session_id="b-1")
    assert chat_start(None, build_job, "design") == ChatStart(None, False, None, 0.0)


COMMENTS = [
    Comment("bot", "**[designer]**\n\n## Approach\nOld design", "1"),
    Comment("arvind", "Use a queue.", "2"),
    Comment("bot", "**[designer]**\n\n## Approach\nNew design", "3"),
    Comment("arvind", "Looks good.", "4"),
    Comment("bot", "**[builder]**\n\nBuilt it.\n\nCOMMIT: feat: x", "5"),
]


def test_design_context() -> None:
    task = issue(1, "Chat", "design", description="Talk to the agent.")
    context = chat_context(task, COMMENTS[:4])
    assert "You are the designer" in context
    assert "# Task PRE-1: Chat\n\nTalk to the agent." in context
    assert "# Current design output\n\n**[designer]**\n\n## Approach\nNew design" in (
        context
    )
    assert "arvind: Use a queue.\n\narvind: Looks good." in context
    assert "Old design" not in context
    assert "worktree" not in context


def test_build_context_has_the_design_and_the_rules() -> None:
    context = chat_context(issue(1, "Chat", "build"), COMMENTS)
    assert "You are the builder" in context
    assert "Do not commit" in context
    assert "# Approved design\n\n**[designer]**\n\n## Approach\nNew design" in context
    assert "# Current build output\n\n**[builder]**" in context
    assert "(no description)" in context


def test_a_chat_follows_its_role_guide() -> None:
    context = chat_context(issue(1, "Chat", "build"), COMMENTS, "Reuse utils.py.")
    guide = "# This project's guide for the builder"
    assert guide in context
    assert context.index("Do not commit") < context.index(guide)
    assert context.index(guide) < context.index("# Task PRE-1")
    assert "guide" not in chat_context(issue(1, "Chat", "build"), COMMENTS)


async def test_a_task_chat_reads_its_guide_from_the_repo(
    chat: Chat, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    write_guide(str(repo), "designer", "Designs go in docs/.")
    write_guide(str(repo), "builder", "Builder only.")
    session = await open_task_chat(
        tmp_path, str(repo), issue(1, "Chat", "design"), [], None, chat.record,
        client_factory=chat.factory,
    )  # fmt: skip
    prompt = chat.client.options.system_prompt["append"]
    assert "Designs go in docs/." in prompt
    assert "Builder only." not in prompt
    await session.close()


def test_a_design_chat_without_output_asks_questions_first() -> None:
    context = chat_context(issue(1, "Chat", "design"), [])
    assert "Do not write a design until the user says so" in context
    with_output = chat_context(issue(1, "Chat", "design"), COMMENTS[:4])
    assert "talk through the design output" in with_output
    assert "Do not write a design" not in with_output


def test_context_without_output() -> None:
    context = chat_context(issue(1, "Chat", "design"), [])
    assert "# Current design output\n\n(none yet)" in context
    assert "# Comments, oldest first\n\n(none)" in context


async def test_open_task_chat_starts_fresh_then_continues(
    chat: Chat, tmp_path: Path
) -> None:
    task = issue(1, "Chat", "design")
    session = await open_task_chat(
        tmp_path, "/repo", task, COMMENTS[:4], None, chat.record,
        client_factory=chat.factory,
    )  # fmt: skip
    options = chat.client.options
    assert options.cwd == "/repo"
    assert options.tools == ["Read", "Grep", "Glob"]
    assert options.allowed_tools == []
    assert options.disallowed_tools == []
    assert options.max_budget_usd == 40.0
    assert options.resume is None
    assert "New design" in options.system_prompt["append"]
    await session.send("hi")
    chat.client.push(result(0.2, session_id="chat-1"))
    await chat.wait_turns(1)
    await session.close()
    assert load_chat(tmp_path, "PRE-1", "design") == ChatRecord(
        "chat-1", None, 0.2, 0.2
    )

    session = await open_task_chat(
        tmp_path, "/repo", task, COMMENTS[:4], None, chat.record,
        budget_usd=0.5, client_factory=chat.factory,
    )  # fmt: skip
    options = chat.client.options
    assert (options.resume, options.fork_session) == ("chat-1", False)
    assert "append" not in options.system_prompt
    assert options.max_budget_usd == 0.5
    await session.close()


async def test_open_task_chat_forks_the_stage_session(
    chat: Chat, tmp_path: Path
) -> None:
    session = await open_task_chat(
        tmp_path, "/repo", issue(1, "Chat", "design"), [], job(), chat.record,
        client_factory=chat.factory,
    )  # fmt: skip
    assert (chat.client.options.resume, chat.client.options.fork_session) == (
        "stage-1",
        True,
    )
    await session.send("hi")
    chat.client.push(result(1.0, session_id="fork-1"))
    turns = await chat.wait_turns(1)
    assert turns[0].cost_usd == pytest.approx(0.2)
    await session.close()
    assert load_chat(tmp_path, "PRE-1", "design") == ChatRecord(
        "fork-1", "stage-1", 1.0, pytest.approx(0.2)
    )


def said(uuid: str, content: object) -> SessionMessage:
    return SessionMessage("user", uuid, "s", {"role": "user", "content": content})


def answered(uuid: str, *blocks: dict, model: str = "claude") -> SessionMessage:
    body = {"role": "assistant", "model": model, "content": list(blocks)}
    return SessionMessage("assistant", uuid, "s", body)


STAGE_RUN = [
    said("s1", "Design the chat"),
    answered("s2", {"type": "text", "text": "Done."}),
]

CHAT_RUN = [
    *STAGE_RUN,
    said("c1", "why two files?"),
    answered("c2", {"type": "thinking", "thinking": "hmm"}),
    answered("c3", {"type": "tool_use", "id": "t", "name": "Read",
                    "input": {"file_path": "src/chat.py"}}),
    said("c4", [{"type": "tool_result", "tool_use_id": "t", "content": "..."}]),
    answered("c5", {"type": "text", "text": "One is the engine."}),
    answered("c6", {"type": "text", "text": "The other draws it."}),
    said("c7", "  \n"),
    said("c8", "write it all again"),
    said("c9", [{"type": "text", "text": "[Request interrupted by user]"}]),
    answered("c10", {"type": "text", "text": "No response requested."},
             model="<synthetic>"),
    said("c11", [{"type": "text", "text": "a list message"}]),
]  # fmt: skip


@pytest.fixture
def transcripts(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[SessionMessage]]:
    stored = {"stage-1": STAGE_RUN, "chat-1": CHAT_RUN}

    def get_session_messages(session_id: str, directory: str) -> list[SessionMessage]:
        assert directory == "/repo"
        return stored.get(session_id, [])

    monkeypatch.setattr(chat_module, "get_session_messages", get_session_messages)
    return stored


def test_history_shows_what_was_said_in_the_chat(transcripts) -> None:
    assert read_history("chat-1", "/repo", "stage-1") == (
        "why two files?",
        ToolCall("Read", "src/chat.py"),
        TextChunk("One is the engine.\n\nThe other draws it."),
        "write it all again",
        Notice("Stopped."),
        "a list message",
    )


def test_history_of_a_fresh_chat_starts_at_its_first_message(transcripts) -> None:
    history = read_history("chat-1", "/repo", None)
    assert history[:2] == ("Design the chat", TextChunk("Done."))


async def test_a_continued_chat_shows_its_history_and_total_cost(
    chat: Chat, tmp_path: Path, transcripts
) -> None:
    save_chat(tmp_path, "PRE-1", "design", ChatRecord("chat-1", "stage-1", 1.2, 0.4))
    session = await open_task_chat(
        tmp_path, "/repo", issue(1, "Chat", "design"), [], job(), chat.record,
        client_factory=chat.factory,
    )  # fmt: skip
    assert chat.client.options.resume == "chat-1"
    assert chat.events == [History(read_history("chat-1", "/repo", "stage-1"))]
    assert session.cost_usd == 0.4
    await session.close()


async def test_a_new_fork_has_no_history(
    chat: Chat, tmp_path: Path, transcripts
) -> None:
    session = await open_task_chat(
        tmp_path, "/repo", issue(1, "Chat", "design"), [], job(), chat.record,
        client_factory=chat.factory,
    )  # fmt: skip
    assert chat.client.options.fork_session
    assert chat.events == []
    await session.close()


async def test_unreadable_history_is_a_notice(
    chat: Chat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def get_session_messages(session_id: str, directory: str) -> list[SessionMessage]:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(chat_module, "get_session_messages", get_session_messages)
    save_chat(tmp_path, "PRE-1", "design", ChatRecord("chat-1", None, 0.3, 0.3))
    session = await open_task_chat(
        tmp_path, "/repo", issue(1, "Chat", "design"), [], None, chat.record,
        client_factory=chat.factory,
    )  # fmt: skip
    assert len(chat.events) == 1
    assert isinstance(chat.events[0], Notice)
    assert chat.events[0].text.startswith("Could not show the earlier messages")
    assert session.open
    await session.close()


async def test_build_chat_runs_in_the_worktree(
    chat: Chat, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def ensure_worktree(repo: str, identifier: str) -> Worktree:
        return Worktree(tmp_path / "wt" / identifier, f"bb/{identifier}")

    monkeypatch.setattr(chat_module, "ensure_worktree", ensure_worktree)
    session = await open_task_chat(
        tmp_path, "/repo", issue(1, "Chat", "build"), [], None, chat.record,
        client_factory=chat.factory,
    )  # fmt: skip
    options = chat.client.options
    assert options.cwd == str(tmp_path / "wt" / "PRE-1")
    assert options.tools == ["Read", "Grep", "Glob", "Edit", "Write", "Bash"]
    assert "Edit" in options.allowed_tools
    assert "Bash(git commit *)" in options.disallowed_tools
    assert options.max_budget_usd == 40.0
    await session.close()


async def test_verify_has_no_chat(chat: Chat, tmp_path: Path) -> None:
    with pytest.raises(ChatError, match="verify"):
        await open_task_chat(
            tmp_path, "/repo", issue(1, "Chat", "verify"), [], None,
            chat.record, client_factory=chat.factory,
        )  # fmt: skip


async def test_a_record_that_cannot_be_saved_is_a_notice(
    chat: Chat, tmp_path: Path
) -> None:
    root = tmp_path / "state"
    root.mkdir()
    (root / "chats").write_text("a file where the folder should be")
    session = await open_task_chat(
        root, "/repo", issue(1, "Chat", "design"), [], None, chat.record,
        client_factory=chat.factory,
    )  # fmt: skip
    await session.send("hi")
    chat.client.push(result(0.1))
    await chat.wait(lambda: any(isinstance(e, Notice) for e in chat.events))
    assert session.open
    await session.close()


def test_chat_records_round_trip(tmp_path: Path) -> None:
    assert load_chat(tmp_path, "PRE-1", "design") is None
    save_chat(tmp_path, "PRE-1", "design", ChatRecord("c", "s", 1.5, 0.5))
    save_chat(tmp_path, "PRE-1", "build", ChatRecord("b", None, 0, 0))
    assert load_chat(tmp_path, "PRE-1", "design") == ChatRecord("c", "s", 1.5, 0.5)
    assert load_chat(tmp_path, "PRE-1", "build") == ChatRecord("b", None, 0.0, 0.0)
    assert (tmp_path / "chats").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(("forked_from", "spent"), [("null", 1.5), ('"stage-1"', 0.0)])
def test_records_without_spend_guess_it(
    tmp_path: Path, forked_from: str, spent: float
) -> None:
    path = chat_path(tmp_path, "PRE-1", "design")
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"version": 1, "session_id": "c", '
        f'"forked_from": {forked_from}, "total_usd": 1.5}}',
        encoding="utf-8",
    )
    record = load_chat(tmp_path, "PRE-1", "design")
    assert record is not None
    assert record.spent_usd == spent


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"version": 2, "session_id": "c", "forked_from": null, "total_usd": 1}',
        '{"version": 1, "session_id": "", "forked_from": null, "total_usd": 1}',
        '{"version": 1, "session_id": "c", "forked_from": 3, "total_usd": 1}',
        '{"version": 1, "session_id": "c", "forked_from": null, "total_usd": true}',
        '{"version": 1, "session_id": "c", "forked_from": null}',
        '{"version": 1, "session_id": "c", "forked_from": null, "total_usd": 1, '
        '"spent_usd": "x"}',
    ],
)
def test_unreadable_chat_records_read_as_nothing(tmp_path: Path, content: str) -> None:
    path = chat_path(tmp_path, "PRE-1", "design")
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert load_chat(tmp_path, "PRE-1", "design") is None


def test_unsafe_names_are_never_paths(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        chat_path(tmp_path, "../x", "design")


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, None), ("", None), (" 3.5 ", 3.5), ("1", 1.0)]
)
def test_chat_budget_setting(raw: str | None, expected: float | None) -> None:
    env = {"LINEAR_API_KEY": "k"}
    if raw is not None:
        env["BUILDBANANAS_CHAT_BUDGET_USD"] = raw
    assert read_settings(env).chat_budget_usd == expected


@pytest.mark.parametrize("raw", ["0", "-1", "abc", "nan", "inf"])
def test_bad_chat_budget_is_refused(raw: str) -> None:
    env = {"LINEAR_API_KEY": "k", "BUILDBANANAS_CHAT_BUDGET_USD": raw}
    with pytest.raises(SettingsError, match="BUILDBANANAS_CHAT_BUDGET_USD"):
        read_settings(env)


FINAL_DESIGN_TEXT = """## Approach
Use a queue.
## Files to change
- chat.py
## Risks
None.
## Open questions
None.
## Changes from chat
- polling → queue"""


@pytest.mark.parametrize(
    ("stage", "text", "missing"),
    [
        ("design", FINAL_DESIGN_TEXT, None),
        ("design", FINAL_DESIGN_TEXT.lower(), None),
        (
            "design",
            FINAL_DESIGN_TEXT.replace("## Risks", "Risks"),
            "## Risks",
        ),
        (
            "design",
            "## Approach\nx\n## Approach to changes from chat",
            "## Files to change, ## Risks, ## Open questions, ## Changes from chat",
        ),
        (
            "build",
            "Renamed it.\n\n## Changes from chat\n- renamed\n\nCOMMIT: fix: x",
            None,
        ),
        ("build", "Renamed it.\n\nCOMMIT: fix: x", "## Changes from chat"),
        ("build", "## Changes from chat\n- renamed", "the COMMIT: line"),
    ],
)
def test_final_problem(stage: str, text: str, missing: str | None) -> None:
    assert final_problem(stage, text) == missing


def test_final_prompts_ask_for_the_stage_format() -> None:
    design = final_prompt("design")
    assert "## Approach\n## Files to change\n## Risks\n## Open questions" in design
    assert "## Changes from chat" in design
    build = final_prompt("build")
    assert "## Changes from chat" in build
    assert "Do not change any files" in build
    assert "COMMIT:" in build
