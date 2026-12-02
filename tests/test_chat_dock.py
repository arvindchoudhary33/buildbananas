import contextlib
import subprocess
from pathlib import Path

import pytest
from claude_agent_sdk import SessionMessage
from conftest import job, wait_for
from sdk_fakes import FakeClient, result, text, tool
from textual.widgets import Markdown, Static

from buildbananas.core.models import Comment, Issue
from buildbananas.services import chat as chat_module
from buildbananas.services.chat import ChatError
from buildbananas.state.chat_files import ChatRecord, save_chat
from buildbananas.ui import app as app_module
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

    monkeypatch.setattr(app_module, "open_task_chat", open_task_chat)
    return chats


@pytest.fixture
def chat_app(make_app, tmp_path: Path):
    def make() -> BuildBananasApp:
        app = make_app()
        app.repo = str(tmp_path)
        return app

    return make


async def press_text(pilot, value: str) -> None:
    await pilot.press(*(KEY_NAMES.get(char, char) for char in value))


async def loaded(app: BuildBananasApp, pilot) -> None:
    await wait_for(pilot, lambda: app.board.issue is not None)
    await wait_for(pilot, lambda: not any(w.is_running for w in app.workers))


async def opened(app: BuildBananasApp, pilot) -> ChatDock:
    await loaded(app, pilot)
    await pilot.press("c")
    dock = app.chat_dock
    await wait_for(pilot, lambda: dock.state == "open")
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
    await press_text(pilot, message)
    await pilot.press("escape", "enter")


async def test_c_opens_the_dock_ready_to_type(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        assert dock.display
        assert app.focused_pane() == "chat"
        assert app.keys.mode is Mode.INSERT
        assert not dock.input.read_only
        assert dock.border_title == "Chat PRE-336 · design"
        assert dock.border_subtitle == "ready · $0.00"
        # The stage's comments seed a chat that starts fresh.
        assert chats.opened == [("PRE-336", 2)]
        assert chats.client.options.cwd == app.repo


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
        assert dock.last_reply == "Because **one** is the engine.\n\nChecked."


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
        await wait_for(pilot, lambda: dock.busy)
        await pilot.press("escape")
        await wait_for(pilot, lambda: chats.client.interrupts == 1)
        assert dock.border_subtitle == "stopping · $0.00"
        chats.client.push(result(0.05, terminal_reason="aborted_streaming"))
        await wait_for(pilot, lambda: dock.border_subtitle == "ready · $0.05")
        await pilot.pause()
        assert transcript(dock)[-1] == "chat--notice:Stopped."
        assert app.chat_dock.display


async def test_q_closes_the_chat_and_its_session(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("escape", "q")
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert not dock.display
        assert app.focused_pane() == "detail"
        assert app.context().chat is None


async def test_ctrl_w_q_closes_the_chat(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("escape", "ctrl+w", "q")
        await wait_for(pilot, lambda: chats.client.disconnected)
        assert not dock.display


async def test_s_and_c_refuse_each_other(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        notes = notes_of(app)
        await pilot.press("escape", "ctrl+w", "h", "s")
        assert notes[-1] == "PRE-336 has a chat open: close it first (q in the chat)"
        await pilot.press("ctrl+w", "j", "q", "ctrl+w", "h", "j")
        app.store.set_jobs({"PRE-371": job("PRE-371", "running")})
        await pilot.press("c")
        assert "PRE-371 has an agent running (running)" in notes[-1]
        assert not app.chat_dock.display


async def test_c_on_another_task_moves_the_chat(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        first = chats.client
        await pilot.press("escape", "ctrl+w", "h", "j", "c")
        await wait_for(pilot, lambda: len(chats.clients) == 2)
        await wait_for(pilot, lambda: dock.state == "open")
        assert first.disconnected
        assert dock.identifier == "PRE-371"
        assert transcript(dock) == []


async def test_a_busy_chat_is_not_replaced(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await send(pilot, "think hard")
        await wait_for(pilot, lambda: dock.busy)
        notes = notes_of(app)
        await pilot.press("ctrl+w", "h", "j", "c")
        assert "still answering" in notes[-1]
        assert dock.identifier == "PRE-336"


async def test_tab_out_of_insert_returns_to_normal(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await pilot.press("tab")
        assert app.focused_pane() != "chat"
        assert app.keys.mode is Mode.NORMAL
        assert dock.input.read_only
        await pilot.press("ctrl+w", "j")
        assert app.focused_pane() == "chat"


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
        await wait_for(pilot, lambda: dock.last_reply == "Hello.")
        await pilot.press("y", "y", "p")
        assert notes[-1] == "Yanked the last reply"
        assert dock.input.text == "Hello."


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

    monkeypatch.setattr(app_module.subprocess, "run", run)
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
        app_module.subprocess,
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
        await wait_for(pilot, lambda: dock.state == "ended")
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

    monkeypatch.setattr(app_module, "open_task_chat", broken)
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        await pilot.press("c")
        dock = app.chat_dock
        await wait_for(pilot, lambda: dock.state == "failed")
        await pilot.pause()
        assert transcript(dock) == [
            "chat--notice:Could not open: Could not start Claude: no claude"
        ]
        assert dock.border_subtitle == "failed · $0.00"


async def test_the_chat_budget_setting_reaches_the_session(
    chat_app, chats: Chats
) -> None:
    app = chat_app()
    app.chat_budget_usd = 0.75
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
    monkeypatch.setattr(app_module, "fetch_comments", fetch_comments)
    async with app.run_test(size=(120, 36)) as pilot:
        await loaded(app, pilot)
        app.store.comments.pop("PRE-336")
        await pilot.press("c")
        await wait_for(pilot, lambda: app.chat_dock.state == "open")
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
        assert app.focused_pane() == pane
        assert app.keys.mode is Mode.NORMAL
        assert chats.client.interrupts == 0
        assert app.chat_dock.display


async def test_esc_from_a_zoomed_chat_unzooms_first(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        await pilot.press("escape", "ctrl+w", "o")
        assert app.zoomed
        await pilot.press("escape")
        assert not app.zoomed
        assert app.focused_pane() == "chat"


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
        assert app.focused_pane() == "chat"


async def test_ctrl_bracket_is_escape(chat_app, chats: Chats) -> None:
    app = chat_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await opened(app, pilot)
        await pilot.press("ctrl+left_square_bracket")
        assert app.keys.mode is Mode.NORMAL
        assert app.chat_dock.input.read_only
        await pilot.press("ctrl+left_square_bracket")
        assert app.focused_pane() == "board"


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
    chat_app, chats: Chats, monkeypatch: pytest.MonkeyPatch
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
    save_chat(app.jobs_root, "PRE-336", "design", ChatRecord("chat-1", None, 0.3, 0.3))
    async with app.run_test(size=(120, 36)) as pilot:
        dock = await opened(app, pilot)
        await wait_for(pilot, lambda: len(dock.log.children) == 2)
        assert transcript(dock) == ["chat--user:why two files?", "md:One **engine**."]
        assert dock.border_subtitle == "ready · $0.30"
        assert dock.last_reply == "One **engine**."
        await send(pilot, "and now?")
        chats.client.push(text("Now this."), result(0.5))
        await wait_for(pilot, lambda: dock.border_subtitle == "ready · $0.50")
        assert transcript(dock)[2:] == ["chat--user:and now?", "md:Now this."]
