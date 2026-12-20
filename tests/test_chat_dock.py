import asyncio
import contextlib
import dataclasses
import json
import subprocess
from pathlib import Path

import pytest
from bananad_harness import served, state_root
from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    SessionMessage,
    ToolPermissionContext,
)
from conftest import DISCUSSION, SAMPLE, job, wait_for
from sdk_fakes import FakeClient, result, text, tool, usage
from textual.widgets import Markdown, Static

from buildbananas.core.build_report import tree_of
from buildbananas.core.models import STAGES, Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import chat as chat_module
from buildbananas.services import chat_service as chat_service_module
from buildbananas.services import tasks as tasks_module
from buildbananas.services.chat import ChatError, final_prompt
from buildbananas.services.console import DENIED, SETUP_REQUEST
from buildbananas.services.steer import READ
from buildbananas.services.worktree import NoChangesError, Worktree
from buildbananas.state.chat_files import (
    ChatRecord,
    console_path,
    save_chat,
    save_record,
)
from buildbananas.state.job_files import EVENTS_FILE, job_folder, read_steers
from buildbananas.ui import project_screen as screen_module
from buildbananas.ui.app import BuildBananasApp
from buildbananas.ui.keys.engine import Mode
from buildbananas.ui.widgets.chat_dock import ChatDock

KEY_NAMES = {" ": "space", "$": "dollar_sign", "\n": "enter"}


class Chats:
    def __init__(self) -> None:
        self.clients: list[FakeClient] = []
        self.opened: list[tuple[str, int]] = []

    def factory(self, options) -> FakeClient:
        client = FakeClient(options)
        self.clients.append(client)
        return client

    @property
    def client(self) -> FakeClient:
        return self.clients[-1]


@pytest.fixture
def chats(monkeypatch: pytest.MonkeyPatch) -> Chats:
    chats = Chats()

    async def open_task_chat(root, repo, issue, comments, *args):
        chats.opened.append((issue.identifier, len(comments)))
        return await chat_module.open_task_chat(
            root, repo, issue, comments, *args, client_factory=chats.factory
        )

    monkeypatch.setattr(chat_service_module, "open_task_chat", open_task_chat)

    async def open_console(*args):
        return await chat_module.open_console(*args, client_factory=chats.factory)

    monkeypatch.setattr(chat_service_module, "open_console", open_console)
    return chats


@pytest.fixture
def chat_app(make_app):
    def make(settings: dict[str, str] | None = None) -> BuildBananasApp:
        return make_app(settings=settings)

    return make


async def press_text(pilot, value: str) -> None:
    await pilot.press(*(KEY_NAMES.get(char, char) for char in value))


async def loaded(app: BuildBananasApp, pilot) -> None:
    await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
    await wait_for(pilot, lambda: not any(w.is_running for w in app.workers))


async def opened(app: BuildBananasApp, pilot) -> ChatDock:
    await loaded(app, pilot)
    await pilot.press("c")
    dock = app.project_screen.chat_dock
    await wait_for(pilot, lambda: dock.chat.state == "open")
    return dock


def removed_file_exists(path: str) -> bool:
    return Path(path).exists()


def notes_of(app: BuildBananasApp) -> list[str]:
    notes: list[str] = []
    app.notify = lambda message, **_: notes.append(message)
    return notes


def transcript(dock: ChatDock) -> list[str]:
    lines = []
    for child in dock.log.children:
        if isinstance(child, Markdown):
            lines.append(f"md:{child.source}")
        elif isinstance(child, Static):
            lines.append(f"{' '.join(child.classes)}:{child.render()}")
    return lines


async def send(pilot, message: str) -> None:
    """Send from the chat input, and wait until it reached the client.

    The app sends from a worker; a reply pushed before that would answer a message
    the client has not had yet, which the real API never does.
    """
    await press_text(pilot, message)
    await pilot.press("escape", "enter")
    workers = pilot.app.workers
    await wait_for(
        pilot, lambda: all(w.is_finished for w in workers if w.group == "chat-send")
    )


async def test_c_opens_the_dock_ready_to_type(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        assert dock.display
        assert app.project_screen.focused_pane() == "chat"
        assert app.keys.mode is Mode.INSERT
        assert not dock.input.read_only
        assert dock.border_title == "Chat · PRE-336 · design"
        assert dock.border_subtitle == "ready · $0.00"
        # The stage's comments seed a chat that starts fresh.
        assert chats.opened == [("PRE-336", 2)]
        assert chats.client.options.cwd == app.project_screen.repo


async def test_the_header_shows_the_chats_context(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await send(pilot, "why two files?")
        await wait_for(pilot, lambda: chats.client.sent == ["why two files?"])
        chats.client.push(
            tool("Read", {"file_path": "src/chat.py"}, usage=usage(2, 240_000, 900)),
            result(0.12),
        )
        await wait_for(
            pilot, lambda: dock.border_subtitle == "ready · 240k context · $0.12"
        )


async def test_a_turn_streams_into_the_transcript(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await send(pilot, "why two files?")
        await wait_for(pilot, lambda: chats.client.sent == ["why two files?"])
        assert dock.input.text == ""
        assert app.keys.mode is Mode.NORMAL
        assert dock.border_subtitle == "answering · $0.00"
        chats.client.push(
            text("Because **one** "),
            text("is the engine."),
            tool("Read", {"file_path": "src/chat.py"}),
            text("Checked."),
            result(0.12),
        )
        await wait_for(pilot, lambda: dock.border_subtitle == "ready · $0.12")
        await pilot.pause()
        assert transcript(dock) == [
            "chat--user:why two files?",
            "md:Because **one** is the engine.",
            "chat--tool:Read src/chat.py",
            "md:Checked.",
        ]
        assert (
            served(app).chats.last_reply == "Because **one** is the engine.\n\nChecked."
        )


async def test_enter_and_shift_enter_add_lines_in_insert(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await press_text(pilot, "one\ntwo")
        await pilot.press("shift+enter")
        await press_text(pilot, "three")
        assert dock.input.text == "one\ntwo\nthree"
        assert chats.client.sent == []


async def test_a_message_mid_turn_shows_where_it_was_sent(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await send(pilot, "rename it")
        chats.client.push(text("Renaming"))
        await wait_for(pilot, lambda: len(dock.log.children) == 2)
        await pilot.press("i")
        await send(pilot, "keep an alias")
        chats.client.push(text("Kept."), result(0.3))
        await wait_for(pilot, lambda: dock.border_subtitle == "ready · $0.30")
        await pilot.pause()
        assert chats.client.sent == ["rename it", "keep an alias"]
        assert transcript(dock) == [
            "chat--user:rename it",
            "md:Renaming",
            "chat--user:keep an alias",
            "md:Kept.",
        ]


async def test_esc_in_normal_stops_a_running_reply(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("ctrl+w", "j", "i")
        await send(pilot, "write it all out")
        await wait_for(pilot, lambda: dock.chat.busy)
        await pilot.press("escape")
        await wait_for(pilot, lambda: chats.client.interrupts == 1)
        assert dock.border_subtitle == "stopping · $0.00"
        chats.client.push(result(0.05, terminal_reason="aborted_streaming"))
        await wait_for(pilot, lambda: dock.border_subtitle == "ready · $0.05")
        await pilot.pause()
        assert transcript(dock)[-1] == "chat--notice:Stopped."
        assert app.project_screen.chat_dock.display


async def test_the_workspace_shows_the_task_or_the_chat(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        assert not app.project_screen.detail.display
        await pilot.press("escape", "ctrl+w", "l")
        assert app.project_screen.focused_pane() == "detail"
        assert app.project_screen.detail.display and not dock.display
        assert dock.chat.is_open
        await pilot.press("ctrl+w", "h")
        assert app.project_screen.detail.display
        await pilot.press("c")
        assert app.project_screen.focused_pane() == "chat"
        assert dock.display and not app.project_screen.detail.display
        await pilot.press("tab")
        assert app.project_screen.focused_pane() == "board"
        assert dock.display
        await pilot.press("tab")
        assert app.project_screen.detail.display and not dock.display
        await pilot.press("tab", "q")
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert app.project_screen.detail.display and not dock.display


async def test_q_closes_the_chat_and_its_session(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("escape", "q")
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert not dock.display
        assert app.project_screen.focused_pane() == "detail"
        assert app.project_screen.context().chat is None


async def test_a_second_q_asks_before_quitting(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        exits: list[bool] = []
        app.exit = lambda *_, **__: exits.append(True)
        await pilot.press("escape", "q", "q")
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert not dock.display
        assert app.question is not None
        await pilot.press("n")
        assert exits == []


async def test_dd_closes_the_task_and_its_open_chat(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, str]] = []

    async def set_status(api_key: str, issue: Issue, status: str) -> None:
        sent.append((issue.identifier, status))

    monkeypatch.setattr(tasks_module, "set_status", set_status)
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("escape", "ctrl+w", "h", "d", "d")
        question = app.question.query_one("#question-text", Static).render()
        assert str(question) == "Close PRE-336?\n\n1. Set Canceled\n2. Close its chat"
        await pilot.press("y")
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert sent == [("PRE-336", "Canceled")]
        assert not dock.display
        assert app.project_screen.context().chat is None


async def test_ctrl_w_q_closes_the_chat(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("escape", "ctrl+w", "q")
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert not dock.display


async def test_s_is_refused_on_a_running_agent(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        notes = notes_of(app)
        await pilot.press("j")
        app.project_screen.store.set_jobs({"PRE-371": job("PRE-371", "running")})
        await pilot.press("s")
        assert notes[-1].startswith("PRE-371 already has an agent")
        assert app.question is None


async def test_c_on_another_task_moves_the_chat(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        first = chats.client
        await pilot.press("escape", "ctrl+w", "h", "j", "c")
        await wait_for(pilot, lambda: len(chats.clients) == 2)
        await wait_for(pilot, lambda: dock.chat.state == "open")
        assert first.disconnected
        assert dock.chat.identifier == "PRE-371"
        assert transcript(dock) == []


async def test_a_busy_chat_is_not_replaced(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await send(pilot, "think hard")
        await wait_for(pilot, lambda: dock.chat.busy)
        notes = notes_of(app)
        await pilot.press("ctrl+w", "h", "j", "c")
        assert "still answering" in notes[-1]
        assert dock.chat.identifier == "PRE-336"


async def test_tab_out_of_insert_returns_to_normal(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("tab")
        assert app.project_screen.focused_pane() != "chat"
        assert app.keys.mode is Mode.NORMAL
        assert dock.input.read_only
        await pilot.press("ctrl+w", "j")
        assert app.project_screen.focused_pane() == "chat"


async def test_vim_edits_in_normal_mode(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        field = dock.input
        await press_text(pilot, "foo bar baz")
        await pilot.press("escape", "0", "d", "w")
        assert field.text == "bar baz"
        await pilot.press("u")
        assert field.text == "foo bar baz"
        await pilot.press("dollar_sign", "b", "c", "w")
        assert app.keys.mode is Mode.INSERT
        await press_text(pilot, "qux")
        await pilot.press("escape")
        assert field.text == "foo bar qux"
        await pilot.press("d", "d")
        assert field.text == ""
        await pilot.press("p")
        assert field.text == "\nfoo bar qux"
        await pilot.press("o")
        await press_text(pilot, "end")
        await pilot.press("escape", "2", "w")
        assert field.cursor_location == (2, 2)
        await pilot.press("0", "l", "a")
        await press_text(pilot, "!")
        assert field.text == "\nfoo bar qux\nen!d"


async def test_yy_yanks_the_last_reply(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        notes = notes_of(app)
        await pilot.press("escape", "y", "y")
        assert notes[-1] == "No reply to yank yet"
        await pilot.press("i")
        await send(pilot, "hi")
        chats.client.push(text("Hello."), result(0.01))
        await wait_for(pilot, lambda: served(app).chats.last_reply == "Hello.")
        await pilot.press("y", "y", "p")
        assert notes[-1] == "Yanked the last reply"
        assert dock.input.text == "Hello."


async def test_the_task_copy_keys_stay_out_of_the_chat(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        notes = notes_of(app)
        await pilot.press("escape", "y", "i")
        assert notes[-1] == "yi works in the task list and the workspace"
        assert app.clipboard == ""


async def test_ctrl_g_edits_the_message_in_the_editor(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = chat_app()
    monkeypatch.setenv("VISUAL", "nvim -u NONE")
    ran: list[list[str]] = []

    def run(args: list[str]) -> subprocess.CompletedProcess:
        ran.append(args)
        path = Path(args[-1])
        assert path.read_text(encoding="utf-8") == "draft"
        path.write_text("long\nmessage\n", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(screen_module.subprocess, "run", run)
    monkeypatch.setattr(app, "suspend", contextlib.nullcontext)
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await press_text(pilot, "draft")
        await pilot.press("ctrl+g")
        await wait_for(pilot, lambda: dock.input.text == "long\nmessage")
        assert ran[0][:3] == ["nvim", "-u", "NONE"]
        assert not removed_file_exists(ran[0][-1])


async def test_a_failed_editor_keeps_the_message(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = chat_app()
    monkeypatch.setattr(
        screen_module.subprocess,
        "run",
        lambda args: subprocess.CompletedProcess(args, 1),
    )
    monkeypatch.setattr(app, "suspend", contextlib.nullcontext)
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        notes = notes_of(app)
        await press_text(pilot, "draft")
        await pilot.press("ctrl+g")
        await wait_for(pilot, lambda: bool(notes))
        assert "the message is unchanged" in notes[-1]
        assert dock.input.text == "draft"


async def test_a_chat_that_ends_refuses_messages(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        chats.client.push(OSError("broken pipe"))
        await wait_for(pilot, lambda: dock.chat.state == "ended")
        notes = notes_of(app)
        await send(pilot, "hello?")
        assert "The chat has ended" in notes[-1]
        assert dock.input.text == "hello?"
        await pilot.pause()
        assert "broken pipe" in transcript(dock)[-1]


async def test_a_chat_that_cannot_open_says_why(
    chat_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args) -> None:
        raise ChatError("Could not start Claude: no claude")

    monkeypatch.setattr(chat_service_module, "open_task_chat", broken)
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        await pilot.press("c")
        dock = app.project_screen.chat_dock
        await wait_for(pilot, lambda: dock.chat.state == "failed")
        await pilot.pause()
        assert transcript(dock) == [
            "chat--notice:Could not open: Could not start Claude: no claude"
        ]
        assert dock.border_subtitle == "failed · $0.00"


async def test_the_chat_budget_setting_reaches_the_session(
    chat_app, chats: Chats
) -> None:
    app = chat_app({"BUILDBANANAS_CHAT_BUDGET_USD": "0.75"})
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        assert chats.client.options.max_budget_usd == 0.75


async def test_comments_are_fetched_when_not_loaded_yet(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[str] = []

    async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
        fetched.append(issue.identifier)
        return [Comment("arvind", "note", "2026-12-02T10:00:00Z")]

    app = chat_app()
    monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        app.project_screen.store.comments.pop("PRE-336")
        await pilot.press("c")
        await wait_for(pilot, lambda: app.project_screen.chats.state == "open")
        assert chats.opened == [("PRE-336", 1)]


async def test_quitting_closes_the_session(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
    assert chats.client.disconnected


@pytest.mark.parametrize(
    ("keys", "pane"),
    [
        (("escape",), "board"),
        (("ctrl+w", "h"), "board"),
        (("ctrl+w", "k"), "detail"),
        (("space", "w", "l"), "detail"),
        (("tab",), "board"),
        (("shift+tab",), "detail"),
    ],
)
async def test_normal_mode_keys_leave_the_chat(
    chat_app, chats: Chats, keys: tuple[str, ...], pane: str
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        await pilot.press("escape", *keys)
        assert app.project_screen.focused_pane() == pane
        assert app.keys.mode is Mode.NORMAL
        assert chats.client.interrupts == 0
        assert app.project_screen.chats.is_open
        assert app.project_screen.chat_dock.display == (pane == "board")


async def test_esc_from_a_zoomed_chat_unzooms_first(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        await pilot.press("escape", "ctrl+w", "o")
        assert app.project_screen.zoomed
        await pilot.press("escape")
        assert not app.project_screen.zoomed
        assert app.project_screen.focused_pane() == "chat"


async def test_h_and_l_move_the_cursor_in_the_chat(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await press_text(pilot, "abc")
        await pilot.press("escape")
        assert dock.input.cursor_location == (0, 2)
        await pilot.press("h", "h", "h")
        assert dock.input.cursor_location == (0, 0)
        await pilot.press("2", "l")
        assert dock.input.cursor_location == (0, 2)
        await pilot.press("l")
        assert dock.input.cursor_location == (0, 2)
        assert app.project_screen.focused_pane() == "chat"


async def test_ctrl_bracket_is_escape(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        await pilot.press("ctrl+left_square_bracket")
        assert app.keys.mode is Mode.NORMAL
        assert app.project_screen.chat_dock.input.read_only
        await pilot.press("ctrl+left_square_bracket")
        assert app.project_screen.focused_pane() == "board"


async def test_capital_i_and_a_insert_at_the_line_ends(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await press_text(pilot, "  mid")
        await pilot.press("escape", "I")
        assert app.keys.mode is Mode.INSERT
        await press_text(pilot, "<")
        await pilot.press("escape", "A")
        await press_text(pilot, ">")
        assert dock.input.text == "  <mid>"


async def test_word_objects_act_on_the_word_under_the_cursor(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        field = dock.input
        await press_text(pilot, "fix the old name")
        await pilot.press("escape", "b", "b", "l", "c", "i", "w")
        assert app.keys.mode is Mode.INSERT
        await press_text(pilot, "new")
        await pilot.press("escape")
        assert field.text == "fix the new name"
        await pilot.press("d", "i", "w")
        assert field.text == "fix the  name"
        await pilot.press("u", "d", "a", "w")
        assert field.text == "fix the name"
        await pilot.press("0", "c", "a", "w")
        assert field.text == "the name"
        assert app.keys.mode is Mode.INSERT


async def test_a_reopened_chat_shows_its_history_and_total_cost(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def get_session_messages(session_id: str, directory: str) -> list[SessionMessage]:
        user = {"role": "user", "content": "why two files?"}
        reply = {
            "role": "assistant",
            "content": [{"type": "text", "text": "One **engine**."}],
        }
        return [
            SessionMessage("user", "u1", session_id, user),
            SessionMessage("assistant", "a1", session_id, reply),
        ]

    monkeypatch.setattr(chat_module, "get_session_messages", get_session_messages)
    app = chat_app()
    save_chat(
        state_root(tmp_path), "PRE-336", "design", ChatRecord("chat-1", None, 0.3, 0.3)
    )
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await wait_for(pilot, lambda: len(dock.log.children) == 2)
        assert transcript(dock) == ["chat--user:why two files?", "md:One **engine**."]
        assert dock.border_subtitle == "ready · $0.30"
        assert served(app).chats.last_reply == "One **engine**."
        await send(pilot, "and now?")
        chats.client.push(text("Now this."), result(0.5))
        await wait_for(pilot, lambda: dock.border_subtitle == "ready · $0.50")
        assert transcript(dock)[2:] == ["chat--user:and now?", "md:Now this."]


FINAL = """## Approach
Use a queue.
## Files to change
- chat.py
## Risks
None.
## Open questions
None.
## Changes from chat
- polling → queue"""


class Posts:
    def __init__(self) -> None:
        self.posted: list[tuple[str, str, str]] = []


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> Posts:
    posts = Posts()

    async def finish_stage(
        api_key: str, workflow: Workflow, issue: Issue, role: str, text: str
    ) -> None:
        posts.posted.append((issue.identifier, role, text))

    monkeypatch.setattr(chat_service_module, "finish_stage", finish_stage)
    return posts


async def finalize(app: BuildBananasApp, pilot, chats: Chats, reply: str) -> None:
    await pilot.press("escape", "ctrl+s")
    await wait_for(pilot, lambda: len(chats.client.sent) == 1)
    chats.client.push(text(reply), result(0.3))
    await wait_for(pilot, lambda: not app.project_screen.chats.busy)


async def confirm_shown(app: BuildBananasApp, pilot) -> None:
    # The dialog is the screen as soon as it is pushed, before its text is mounted.
    await wait_for(
        pilot,
        lambda: app.question is not None and bool(app.question.query("#question-text")),
    )


async def test_ctrl_s_posts_the_final_design(
    chat_app, chats: Chats, posts: Posts
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await finalize(app, pilot, chats, FINAL)
        assert chats.client.sent == [final_prompt("design")]
        await confirm_shown(app, pilot)
        question = app.question.query_one("#question-text", Static).render()
        assert str(question) == (
            "Post the chat's final design as the designer handoff on PRE-336 "
            "and set In Review?"
        )
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(posts.posted))
        assert posts.posted == [("PRE-336", "designer", FINAL)]
        await wait_for(
            pilot, lambda: transcript(dock)[-1].startswith("chat--notice:Posted")
        )
        assert transcript(dock) == [
            "chat--notice:Asking for the final design…",
            f"md:{FINAL}",
            "chat--notice:Posted as the designer handoff. PRE-336 is In Review.",
        ]
        assert served(app).chats.final is None


async def test_a_reply_missing_sections_is_not_posted(
    chat_app, chats: Chats, posts: Posts
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await finalize(app, pilot, chats, FINAL.replace("## Risks", "Risks"))
        await wait_for(
            pilot, lambda: transcript(dock)[-1].startswith("chat--notice:Not")
        )
        assert transcript(dock)[-1] == (
            "chat--notice:Not posted: the reply is missing ## Risks. "
            "Ask for it, then press Ctrl-s again."
        )
        assert app.question is None
        assert served(app).chats.final is None
        assert posts.posted == []


async def test_ctrl_s_after_a_cancel_reuses_the_checked_reply(
    chat_app, chats: Chats, posts: Posts
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        await finalize(app, pilot, chats, FINAL)
        await confirm_shown(app, pilot)
        await pilot.press("n")
        await wait_for(pilot, lambda: app.question is None)
        assert posts.posted == []
        await pilot.press("ctrl+s")
        await confirm_shown(app, pilot)
        assert len(chats.client.sent) == 1
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(posts.posted))


async def test_a_message_after_the_final_asks_again(
    chat_app, chats: Chats, posts: Posts
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await finalize(app, pilot, chats, FINAL)
        await confirm_shown(app, pilot)
        await pilot.press("n")
        await pilot.press("i")
        await send(pilot, "one more thing")
        await wait_for(pilot, lambda: len(chats.client.sent) == 2)
        assert served(app).chats.final is None
        chats.client.push(text("Done."), result(0.4))
        await wait_for(pilot, lambda: not dock.chat.busy)
        await pilot.press("ctrl+s")
        await wait_for(pilot, lambda: len(chats.client.sent) == 3)
        assert chats.client.sent[-1] == final_prompt("design")


async def test_ctrl_s_waits_for_a_running_reply(
    chat_app, chats: Chats, posts: Posts
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        notes = notes_of(app)
        await send(pilot, "why?")
        await wait_for(pilot, lambda: chats.client.sent == ["why?"])
        await pilot.press("ctrl+s")
        assert notes[-1] == "The chat is still answering: wait, or stop it with Esc"
        assert chats.client.sent == ["why?"]


async def test_post_needs_a_checked_final(chat_app, chats: Chats, posts: Posts) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        notes = notes_of(app)
        app.project_screen.dispatch(app.project_screen.commands["post"])
        assert notes[-1] == "No final version yet: press Ctrl-s in the chat"


async def test_a_stopped_final_turn_is_not_checked(
    chat_app, chats: Chats, posts: Posts
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("escape", "ctrl+s")
        await wait_for(pilot, lambda: len(chats.client.sent) == 1)
        chats.client.push(text(FINAL), result(0.3, terminal_reason="aborted_streaming"))
        await wait_for(pilot, lambda: transcript(dock)[-1] == "chat--notice:Stopped.")
        await pilot.pause()
        assert app.question is None
        assert served(app).chats.final is None


BUILD_FINAL = "Renamed it.\n\n## Changes from chat\n- renamed\n\nCOMMIT: fix(x): rename"


async def build_chat(app: BuildBananasApp, pilot) -> None:
    await loaded(app, pilot)
    app.project_screen.board.move_to(
        next(
            i
            for i, r in enumerate(app.project_screen.board.rows)
            if getattr(r, "key", "") == "PRE-304"
        )
    )
    await pilot.press("c")
    await wait_for(pilot, lambda: app.project_screen.chats.state == "open")


@pytest.fixture
def worktrees(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    seen: list[str] = []

    async def ensure_worktree(repo: str, identifier: str) -> Worktree:
        return Worktree(tmp_path / "wt" / identifier, f"bb/{identifier}")

    async def handoff_text(worktree: Worktree, agent_text: str) -> str:
        seen.append(agent_text)
        return f"{agent_text}\n\n(git status of {worktree.branch})"

    async def worktree_tree(path: Path) -> str:
        return "aaaa"

    monkeypatch.setattr(chat_module, "ensure_worktree", ensure_worktree)
    monkeypatch.setattr(chat_service_module, "ensure_worktree", ensure_worktree)
    monkeypatch.setattr(chat_service_module, "handoff_text", handoff_text)
    monkeypatch.setattr(chat_service_module, "worktree_tree", worktree_tree)
    return seen


class Edits:
    """The build worktree's tree, which a test changes as the chat would."""

    def __init__(self) -> None:
        self.tree = "aaaa"
        # PRE-304's comments as the app fetches them.
        self.discussion: list[Comment] = []
        self.comments: list[tuple[str, str]] = []
        self.bases: list[str | None] = []

    @property
    def handed_off(self) -> str | None:
        return tree_of(self.discussion[-1].body) if self.discussion else None

    @handed_off.setter
    def handed_off(self, tree: str) -> None:
        body = f"**[builder]**\n\nBuilt it.\n\n**Tree:** `{tree}`"
        self.discussion[:] = [Comment("bot", body, "2026-12-01T12:00:00Z")]


@pytest.fixture
def edits(monkeypatch: pytest.MonkeyPatch, worktrees: list[str]) -> Edits:
    edits = Edits()

    async def worktree_tree(path: Path) -> str:
        return edits.tree

    async def changes_between(path: Path, base: str | None, tree: str) -> list[str]:
        edits.bases.append(base)
        return ["M app.py", "A extra.py"]

    async def add_comment(api_key: str, issue: Issue, body: str) -> None:
        edits.comments.append((issue.identifier, body))

    monkeypatch.setattr(chat_service_module, "worktree_tree", worktree_tree)
    monkeypatch.setattr(chat_service_module, "changes_between", changes_between)
    monkeypatch.setattr(chat_service_module, "add_comment", add_comment)
    # make_app's fetch reads DISCUSSION on each call, so the fake handoffs show.
    monkeypatch.setitem(DISCUSSION, "PRE-304", edits.discussion)
    return edits


async def close_build_chat(app: BuildBananasApp, pilot) -> None:
    await pilot.press("escape", "q")
    await wait_for(pilot, lambda: not app.project_screen.chats.is_open)
    await app.workers.wait_for_complete()


async def test_closing_a_build_chat_records_edits_it_did_not_hand_off(
    chat_app, chats: Chats, edits: Edits
) -> None:
    edits.handed_off = "aaaa"
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await build_chat(app, pilot)
        edits.tree = "bbbb"
        await close_build_chat(app, pilot)
        assert edits.bases == ["aaaa"]
        assert edits.comments == [
            (
                "PRE-304",
                "**[operator]** The build chat changed files that are in no handoff "
                "(tree `bbbb`):\n\n```\nM app.py\nA extra.py\n```\n\n"
                "Post them with Ctrl-s in the chat; approve refuses the build until then.",
            )
        ]


async def test_a_build_chat_that_changed_nothing_records_nothing(
    chat_app, chats: Chats, edits: Edits
) -> None:
    edits.tree = edits.handed_off = "bbbb"
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await build_chat(app, pilot)
        await close_build_chat(app, pilot)
        assert edits.comments == []


async def test_a_build_chat_whose_edits_were_handed_off_records_nothing(
    chat_app, chats: Chats, edits: Edits
) -> None:
    edits.handed_off = "aaaa"
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await build_chat(app, pilot)
        edits.tree = edits.handed_off = "bbbb"
        await close_build_chat(app, pilot)
        assert edits.comments == []


async def test_quitting_records_the_open_build_chat_edits(
    chat_app, chats: Chats, edits: Edits
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await build_chat(app, pilot)
        edits.tree = "bbbb"
    assert edits.bases == [None]
    assert [identifier for identifier, _ in edits.comments] == ["PRE-304"]


async def test_a_build_final_posts_with_the_worktree_state(
    chat_app, chats: Chats, posts: Posts, worktrees: list[str]
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await build_chat(app, pilot)
        await finalize(app, pilot, chats, BUILD_FINAL)
        assert chats.client.sent == [final_prompt("build")]
        await confirm_shown(app, pilot)
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(posts.posted))
        assert worktrees == [BUILD_FINAL]
        assert posts.posted == [
            ("PRE-304", "builder", f"{BUILD_FINAL}\n\n(git status of bb/PRE-304)")
        ]


async def test_a_clean_worktree_posts_nothing(
    chat_app, chats: Chats, posts: Posts, monkeypatch: pytest.MonkeyPatch, worktrees
) -> None:
    async def handoff_text(worktree: Worktree, agent_text: str) -> str:
        raise NoChangesError(agent_text)

    monkeypatch.setattr(chat_service_module, "handoff_text", handoff_text)
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await build_chat(app, pilot)
        notes = notes_of(app)
        await finalize(app, pilot, chats, BUILD_FINAL)
        await confirm_shown(app, pilot)
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(notes) and "worktree" in notes[-1])
        assert notes[-1] == (
            "PRE-304: the worktree has no uncommitted changes, so there is no "
            "build to hand off. Nothing was posted."
        )
        assert posts.posted == []


async def test_a_task_that_moved_stage_posts_nothing(
    chat_app, chats: Chats, posts: Posts
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        notes = notes_of(app)
        await finalize(app, pilot, chats, FINAL)
        await confirm_shown(app, pilot)
        moved = dataclasses.replace(
            app.project_screen.store.issues["PRE-336"],
            labels=("stage: build", "Feature"),
        )
        served(app).service.store.issues["PRE-336"] = moved
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(notes) and "Nothing" in notes[-1])
        assert notes[-1] == (
            "PRE-336 moved to build since the chat opened. Nothing was posted."
        )
        assert posts.posted == []


async def test_a_final_that_arrives_while_typing_waits_for_ctrl_s(
    chat_app, chats: Chats, posts: Posts
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("escape", "ctrl+s")
        await wait_for(pilot, lambda: len(chats.client.sent) == 1)
        await pilot.press("i", "h", "i")
        chats.client.push(text(FINAL), result(0.3))
        await wait_for(pilot, lambda: served(app).chats.final == FINAL)
        await wait_for(
            pilot, lambda: transcript(dock)[-1].startswith("chat--notice:Ready")
        )
        assert app.question is None
        assert dock.input.text == "hi"
        await pilot.press("escape", "ctrl+s")
        await confirm_shown(app, pilot)
        assert len(chats.client.sent) == 1


async def console_opened(app: BuildBananasApp, pilot) -> ChatDock:
    await loaded(app, pilot)
    await pilot.press("C")
    dock = app.project_screen.chat_dock
    await wait_for(pilot, lambda: dock.chat.state == "open")
    return dock


def ask_tool(chats: Chats, name: str, **tool_input) -> asyncio.Task:
    can_use_tool = chats.client.options.can_use_tool
    return asyncio.create_task(
        can_use_tool(f"mcp__console__{name}", tool_input, ToolPermissionContext())
    )


async def test_capital_c_opens_the_console(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await console_opened(app, pilot)
        assert dock.chat.console
        assert dock.border_title == "Console · all tasks"
        assert app.keys.mode is Mode.INSERT
        options = chats.client.options
        assert options.cwd == app.project_screen.repo
        assert options.tools == ["Read", "Grep", "Glob"]
        assert options.allowed_tools == []
        assert options.permission_mode == "default"
        assert set(options.mcp_servers) == {"console"}
        assert "console of a staged workflow" in options.system_prompt["append"]
        assert "Agent Workflow Harness" in options.system_prompt["append"]


def select(app: BuildBananasApp, identifier: str) -> None:
    app.project_screen.board.move_to(
        next(
            i
            for i, r in enumerate(app.project_screen.board.rows)
            if getattr(r, "key", "") == identifier
        )
    )


async def test_c_on_a_task_without_a_stage_chat_asks_the_console(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        select(app, "PRE-390")
        await pilot.press("c")
        dock = app.project_screen.chat_dock
        await wait_for(pilot, lambda: dock.chat.state == "open")
        assert dock.chat.console
        assert chats.opened == []
        assert dock.input.text == "About PRE-390: "
        assert app.keys.mode is Mode.INSERT
        await press_text(pilot, "what is left?")
        assert dock.input.text == "About PRE-390: what is left?"


async def test_setup_opens_the_console_with_the_setup_request(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"setup", "enter")
        dock = app.project_screen.chat_dock
        await wait_for(pilot, lambda: dock.chat.state == "open")
        assert dock.chat.console
        assert dock.input.text == SETUP_REQUEST
        assert app.keys.mode is Mode.INSERT
        tools = chats.client.options.mcp_servers["console"]
        assert tools["type"] == "sdk"


async def test_console_from_the_command_line_is_ready_to_type(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"console", "enter")
        await wait_for(pilot, lambda: app.project_screen.chats.state == "open")
        await pilot.pause()
        assert (app.keys.mode, app.project_screen.focused_pane()) == (
            Mode.INSERT,
            "chat",
        )
        await press_text(pilot, "hi")
        assert app.project_screen.chat_dock.input.text == "hi"


async def test_c_keeps_a_draft_in_the_open_console(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await console_opened(app, pilot)
        await press_text(pilot, "draft")
        await pilot.press("escape", "ctrl+w", "h")
        select(app, "PRE-390")
        await pilot.press("c")
        assert dock.input.text == "draft"
        assert len(chats.clients) == 1


async def test_a_console_write_asks_like_the_key(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved: list[str] = []

    async def approve(api_key: str, workflow: Workflow, issue: Issue) -> str:
        approved.append(issue.identifier)
        return "build"

    monkeypatch.setattr(tasks_module, "approve", approve)
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await console_opened(app, pilot)
        await pilot.press("escape")
        verdict = ask_tool(chats, "approve", task="PRE-336")
        await wait_for(pilot, lambda: app.question is not None)
        question = app.question.query_one("#question-text", Static).render()
        assert str(question) == "Approve PRE-336: design → build, status In Progress?"
        await pilot.press("y")
        assert isinstance(await verdict, PermissionResultAllow)
        assert app.keys.mode is Mode.NORMAL
        tools = app_console_tools(app, chats)
        result = await tools["approve"].handler({"task": "PRE-336"})
        assert result["content"][0]["text"] == "PRE-336 approved, now in build"
        assert approved == ["PRE-336"]


def app_console_tools(app: BuildBananasApp, chats: Chats):
    from buildbananas.services.console import console_tools
    from buildbananas.services.project import ConsoleHost

    project = served(app)
    return console_tools(
        ConsoleHost(project.service),
        project.service.commands,
        project.key,
        project.tasks.api_key,
    ).tools


async def test_a_console_question_waits_while_typing(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await console_opened(app, pilot)
        await pilot.press("h", "i")
        verdict = ask_tool(chats, "approve", task="PRE-336")
        await wait_for(
            pilot,
            lambda: (
                "chat--notice:Waiting for your answer: press Esc to see the question"
                in transcript(dock)
            ),
        )
        assert app.question is None
        assert dock.input.text == "hi"
        await pilot.press("escape")
        await wait_for(pilot, lambda: app.question is not None)
        await pilot.press("n")
        assert await verdict == PermissionResultDeny(message=DENIED)


async def test_closing_the_console_says_no_to_waiting_questions(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await console_opened(app, pilot)
        verdict = ask_tool(chats, "approve", task="PRE-336")
        await wait_for(pilot, lambda: bool(app.project_screen.chats.questions))
        app.project_screen.close_chat()
        assert await verdict == PermissionResultDeny(message=DENIED)
        await pilot.pause()


async def test_console_comments_are_tagged(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[tuple[str, str]] = []

    async def add_comment(api_key: str, issue: Issue, body: str) -> None:
        posted.append((issue.identifier, body))

    monkeypatch.setattr(tasks_module, "add_comment", add_comment)
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await console_opened(app, pilot)
        tools = app_console_tools(app, chats)
        result = await tools["comment"].handler(
            {"task": "PRE-371", "text": "Add retries"}
        )
        assert result["content"][0]["text"] == "Commented on PRE-371"
        assert posted == [("PRE-371", "**[console]** Add retries")]


async def test_the_console_creates_and_closes_tasks(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, str]] = []

    async def create_issue(
        api_key: str, workflow: Workflow, title: str, description: str = ""
    ) -> str:
        sent.append(("create", title))
        return "PRE-500"

    async def set_status(api_key: str, issue: Issue, status: str) -> None:
        sent.append((issue.identifier, status))

    monkeypatch.setattr(tasks_module, "create_issue", create_issue)
    monkeypatch.setattr(tasks_module, "set_status", set_status)
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await console_opened(app, pilot)
        tools = app_console_tools(app, chats)
        created = await tools["new_task"].handler({"title": "Fix it"})
        assert created["content"][0]["text"] == "Created PRE-500: Fix it"
        closed = await tools["close_task"].handler({"task": "PRE-364"})
        assert closed["content"][0]["text"] == "PRE-364 closed (Canceled)"
        assert sent == [("create", "Fix it"), ("PRE-364", "Canceled")]


async def test_the_comment_command_posts_untagged(
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[tuple[str, str]] = []

    async def add_comment(api_key: str, issue: Issue, body: str) -> None:
        posted.append((issue.identifier, body))

    monkeypatch.setattr(tasks_module, "add_comment", add_comment)
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        await pilot.press(":")
        await press_text(pilot, "comment Looks good")
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.question is not None)
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(posted))
        assert posted == [("PRE-336", "Looks good")]


async def test_capital_c_continues_and_console_new_starts_over(
    chat_app, chats: Chats, tmp_path: Path
) -> None:
    app = chat_app()
    path = console_path(state_root(tmp_path), app.project_screen.workflow.project)
    save_record(state_root(tmp_path), path, ChatRecord("console-1", None, 0.2, 0.2))
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await console_opened(app, pilot)
        assert chats.client.options.resume == "console-1"
        assert dock.border_subtitle == "ready · $0.20"
        await pilot.press("escape", ":")
        await press_text(pilot, "console new")
        await pilot.press("enter")
        await wait_for(
            pilot, lambda: len(chats.clients) == 2 and dock.chat.state == "open"
        )
        assert chats.client.options.resume is None
        assert not path.exists()
        assert dock.border_subtitle == "ready · $0.00"


async def test_c_and_capital_c_replace_each_other(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await console_opened(app, pilot)
        await pilot.press("escape", "ctrl+w", "h", "c")
        await wait_for(
            pilot, lambda: dock.chat.state == "open" and not dock.chat.console
        )
        assert dock.chat.identifier == "PRE-336"
        assert chats.clients[0].disconnected
        await pilot.press("escape", "ctrl+w", "h", "C")
        await wait_for(pilot, lambda: dock.chat.state == "open" and dock.chat.console)
        assert chats.clients[1].disconnected


async def test_ctrl_s_has_nothing_to_post_in_the_console(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await console_opened(app, pilot)
        notes = notes_of(app)
        await pilot.press("escape", "ctrl+s")
        assert notes[-1] == "The console has no handoff to post: use c on a task"
        assert chats.client.sent == []


async def test_console_tool_lines_drop_the_server_prefix(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await console_opened(app, pilot)
        await send(pilot, "what is waiting?")
        chats.client.push(
            tool("mcp__console__show_task", {"task": "PRE-336"}), result(0.1)
        )
        await wait_for(pilot, lambda: not dock.chat.busy)
        assert "chat--tool:show_task PRE-336" in transcript(dock)


def add_events(root: Path, identifier: str, *events: dict) -> None:
    folder = job_folder(state_root(root), identifier)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / EVENTS_FILE, "a", encoding="utf-8") as file:
        for event in events:
            file.write(json.dumps(event) + "\n")


def said(text: str) -> dict:
    return {"type": "assistant", "content": [{"type": "text", "text": text}]}


async def test_c_on_a_running_task_steers_its_agent(
    chat_app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    jobs = {"PRE-364": job("PRE-364", "running")}

    async def read_jobs(*_):
        return dict(jobs)

    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    app = chat_app()
    add_events(
        tmp_path,
        "PRE-364",
        said("Reading the runner first."),
        {
            "type": "assistant",
            "content": [{"type": "tool_use", "name": "Read", "input": "runner.py"}],
        },
    )
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        notes = notes_of(app)
        await pilot.press("right_curly_bracket", "j", "c")
        dock = app.project_screen.chat_dock
        await wait_for(pilot, lambda: dock.chat.state == "open")
        await wait_for(pilot, lambda: len(transcript(dock)) == 3)
        assert dock.chat.steering
        assert dock.border_title == "Steer · PRE-364 · designer running"
        assert transcript(dock) == [
            "md:Reading the runner first.",
            "chat--tool:Read runner.py",
            "chat--notice:The designer reads a message after its current step. X stops it.",
        ]
        await press_text(pilot, "use the cache too")
        await pilot.press("escape", "enter")
        await wait_for(
            pilot, lambda: read_steers(state_root(tmp_path), "PRE-364", 0)[0] != []
        )
        (steer,), _ = read_steers(state_root(tmp_path), "PRE-364", 0)
        assert steer.text == "use the cache too"
        add_events(
            tmp_path,
            "PRE-364",
            {"type": "steer", "id": steer.id, "text": steer.text},
            {"type": "replay", "uuid": steer.id},
            said("Using the cache."),
        )
        await wait_for(
            pilot,
            lambda: (
                transcript(dock)[3:]
                == [
                    "chat--user:use the cache too",
                    f"chat--notice:{READ}",
                    "md:Using the cache.",
                ]
            ),
        )
        await pilot.press("ctrl+s")
        assert notes[-1] == (
            "The agent is still working and posts its own handoff when it finishes"
        )
        # One the job never forwards, as the agent had already given its last answer.
        await pilot.press("i")
        await press_text(pilot, "one more thing")
        await pilot.press("escape", "enter")
        await wait_for(
            pilot, lambda: len(read_steers(state_root(tmp_path), "PRE-364", 0)[0]) == 2
        )
        add_events(tmp_path, "PRE-364", {"type": "result", "total_cost_usd": 0.42})
        jobs["PRE-364"] = job("PRE-364", "done")
        served(app).tasks.poll_jobs()
        await wait_for(pilot, lambda: dock.chat.status() == "finished")
        await wait_for(pilot, lambda: len(transcript(dock)) == 9)
        assert transcript(dock)[7:] == [
            "chat--notice:Not delivered, the designer had already given its final answer: "
            "one more thing",
            "chat--notice:The designer finished and posted its handoff. "
            "Close with q, then c chats about it.",
        ]
        assert dock.border_subtitle == "finished · $0.42"
        await pilot.press("i")
        await press_text(pilot, "hello?")
        await pilot.press("escape", "enter")
        assert notes[-1] == (
            "The designer has finished: close with q, then c chats about its output"
        )


class Steps:
    """Linear and the jobs as the steps of `s` change them."""

    def __init__(self, issues: list[Issue]) -> None:
        self.issues = issues
        self.approved: list[str] = []
        self.started: list[tuple[str, str]] = []

    def move(self, identifier: str, **changes) -> None:
        at = next(i for i, t in enumerate(self.issues) if t.identifier == identifier)
        self.issues[at] = dataclasses.replace(self.issues[at], **changes)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch, posts: Posts) -> Steps:
    steps = Steps(list(SAMPLE))

    async def finish_stage(
        api_key: str, workflow: Workflow, issue: Issue, role: str, text: str
    ) -> None:
        posts.posted.append((issue.identifier, role, text))
        steps.move(issue.identifier, status="In Review", status_type="started")

    async def approve(api_key: str, workflow: Workflow, issue: Issue) -> str:
        steps.approved.append(issue.identifier)
        next_stage = STAGES[STAGES.index(issue.stage) + 1]
        steps.move(
            issue.identifier,
            status="In Progress",
            labels=(f"stage: {next_stage}", "Feature"),
        )
        return next_stage

    async def start_job(root, repo: str, issue: Issue) -> None:
        steps.started.append((issue.identifier, issue.stage))

    monkeypatch.setattr(chat_service_module, "finish_stage", finish_stage)
    monkeypatch.setattr(tasks_module, "approve", approve)
    monkeypatch.setattr(tasks_module, "start_job", start_job)
    return steps


def steps_app(make_app, steps: Steps, tmp_path: Path) -> BuildBananasApp:
    return make_app(issues=steps.issues)


async def press_s(app: BuildBananasApp, pilot) -> str:
    await pilot.press("escape", "s")
    await confirm_shown(app, pilot)
    return str(app.question.query_one("#question-text", Static).render())


async def test_s_in_a_design_chat_finishes_it_and_starts_the_build(
    make_app, chats: Chats, steps: Steps, posts: Posts, tmp_path: Path
) -> None:
    app = steps_app(make_app, steps, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        notes = notes_of(app)
        assert await press_s(app, pilot) == (
            "Finish the design of PRE-336 and start the build?\n\n"
            "1. Write the final design\n"
            "2. Post it on Linear as the designer handoff\n"
            "3. Approve: design → build\n"
            "4. Close the chat\n"
            "5. Start the builder"
        )
        await pilot.press("y")
        await wait_for(pilot, lambda: len(chats.client.sent) == 1)
        assert chats.client.sent == [final_prompt("design")]
        assert app.project_screen.context().finishing == {"PRE-336"}
        await wait_for(
            pilot,
            lambda: (
                "chat--notice:Step 1 of 5: Write the final design" in transcript(dock)
            ),
        )
        chats.client.push(text(FINAL), result(0.3))
        await wait_for(pilot, lambda: bool(steps.started))
        assert posts.posted == [("PRE-336", "designer", FINAL)]
        assert steps.approved == ["PRE-336"]
        assert steps.started == [("PRE-336", "build")]
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert not dock.chat.is_open
        assert app.question is None
        await wait_for(pilot, lambda: notes[-1].startswith("PRE-336:"))
        assert notes[-1] == (
            "PRE-336: wrote the final design, posted the designer handoff, "
            "approved the design, closed the chat, started the builder"
        )
        assert app.project_screen.context().finishing == frozenset()


async def test_s_reuses_a_final_the_chat_already_wrote(
    make_app, chats: Chats, steps: Steps, posts: Posts, tmp_path: Path
) -> None:
    app = steps_app(make_app, steps, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        await finalize(app, pilot, chats, FINAL)
        await confirm_shown(app, pilot)
        await pilot.press("n")
        await wait_for(pilot, lambda: app.question is None)
        question = await press_s(app, pilot)
        assert (
            question.splitlines()[2] == "1. Post it on Linear as the designer handoff"
        )
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(steps.started))
        assert len(chats.client.sent) == 1
        assert posts.posted == [("PRE-336", "designer", FINAL)]


async def test_s_stops_when_the_final_misses_a_section(
    make_app, chats: Chats, steps: Steps, posts: Posts, tmp_path: Path
) -> None:
    app = steps_app(make_app, steps, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        notes = notes_of(app)
        await press_s(app, pilot)
        await pilot.press("y")
        await wait_for(pilot, lambda: len(chats.client.sent) == 1)
        chats.client.push(text(FINAL.replace("## Risks", "Risks")), result(0.3))
        await wait_for(pilot, lambda: bool(notes) and notes[-1].startswith("Stopped"))
        assert notes[-1] == (
            "Stopped at step 1 of 5 (Write the final design): The reply is missing "
            "## Risks: ask the chat for it, then press s again"
        )
        assert dock.chat.is_open
        assert served(app).chats.final is None
        assert posts.posted == steps.approved == steps.started == []
        assert app.project_screen.context().finishing == frozenset()


async def test_closing_the_chat_stops_the_steps(
    make_app, chats: Chats, steps: Steps, posts: Posts, tmp_path: Path
) -> None:
    app = steps_app(make_app, steps, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        notes = notes_of(app)
        await press_s(app, pilot)
        await pilot.press("y")
        await wait_for(pilot, lambda: len(chats.client.sent) == 1)
        await pilot.press("q")
        await wait_for(pilot, lambda: any(n.startswith("Stopped") for n in notes))
        assert (
            "Stopped at step 1 of 5 (Write the final design): The chat stopped "
            "before it wrote the final: press s again"
        ) in notes
        assert posts.posted == steps.started == []


async def test_s_in_a_build_chat_hands_the_build_off_to_the_verifier(
    make_app,
    chats: Chats,
    steps: Steps,
    posts: Posts,
    worktrees: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked: list[str] = []

    async def check_handoff(repo: str, identifier: str, handoff: str | None) -> None:
        checked.append(identifier)

    monkeypatch.setattr(tasks_module, "check_handoff", check_handoff)
    app = steps_app(make_app, steps, tmp_path)
    async with app.run_test(size=(120, 36)) as pilot:
        await build_chat(app, pilot)
        notes = notes_of(app)
        question = await press_s(app, pilot)
        assert question == (
            "Finish the build of PRE-304 and start its verification?\n\n"
            "1. Write the final build summary\n"
            "2. Post it on Linear as the builder handoff\n"
            "3. Approve: build → verify, with its worktree checked\n"
            "4. Close the chat\n"
            "5. Start the verifier"
        )
        await pilot.press("y")
        await wait_for(pilot, lambda: len(chats.client.sent) == 1)
        chats.client.push(text(BUILD_FINAL), result(0.3))
        await wait_for(pilot, lambda: bool(notes) and notes[-1].startswith("PRE-304:"))
        assert notes[-1] == (
            "PRE-304: wrote the final build summary, posted the builder handoff, "
            "approved the build, closed the chat, started the verifier"
        )
        assert posts.posted == [
            ("PRE-304", "builder", f"{BUILD_FINAL}\n\n(git status of bb/PRE-304)")
        ]
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert not app.project_screen.chats.is_open
        assert checked == steps.approved == ["PRE-304"]
        assert steps.started == [("PRE-304", "verify")]
