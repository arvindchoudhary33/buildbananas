import asyncio
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from textual.containers import VerticalScroll
from textual.widgets import DataTable, Input, Markdown

from buildbananas.core.commands import COMMANDS
from buildbananas.core.models import Issue
from buildbananas.ui import app as app_module
from buildbananas.ui.app import PENDING_TIMEOUT, WHICH_KEY_DELAY, BuildBananasApp
from buildbananas.ui.widgets.command_line import CommandLine
from buildbananas.ui.widgets.mode_line import ModeLine
from buildbananas.ui.widgets.which_key import WhichKey

WAIT_LIMIT = 10
ISSUES = [
    Issue(
        identifier=f"PRE-{n}",
        title=f"Task {n}",
        status="In Review" if n == 1 else "Todo",
        assignee="me",
        labels=("stage: design",),
        description="line\n\n" * 80,
        url=f"https://linear.app/x/PRE-{n}",
    )
    for n in range(1, 41)
]


@pytest.fixture
def make_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    async def fetch_issues(api_key: str, project: str) -> list[Issue]:
        return ISSUES

    async def fetch_discussion(api_key: str, issue: Issue):
        return None, []

    monkeypatch.setattr(app_module, "fetch_issues", fetch_issues)
    monkeypatch.setattr(app_module, "fetch_discussion", fetch_discussion)

    def make(keymap: str | None = None) -> BuildBananasApp:
        path = tmp_path / "keymap.toml"
        if keymap is not None:
            path.write_text(keymap, encoding="utf-8")
        return BuildBananasApp("key", "Project", None, keymap_path=path)

    return make


async def wait_for(pilot, condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(WAIT_LIMIT):
        while not condition():
            await pilot.pause(0.02)


async def loaded(app: BuildBananasApp, pilot) -> DataTable:
    table = app.query_one(DataTable)
    await wait_for(pilot, lambda: table.row_count == len(ISSUES))
    return table


def mode_line(app: BuildBananasApp) -> str:
    return str(app.query_one(ModeLine).render())


async def test_vim_motions_move_the_board(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        table = await loaded(app, pilot)
        await pilot.press("j", "j")
        assert table.cursor_row == 2
        await pilot.press("k")
        assert table.cursor_row == 1
        await pilot.press("G")
        assert table.cursor_row == len(ISSUES) - 1
        await pilot.press("g", "g")
        assert table.cursor_row == 0
        await pilot.press("5", "j")
        assert table.cursor_row == 5
        await pilot.press("1", "2", "G")
        assert table.cursor_row == 11
        await pilot.press("ctrl+d")
        assert table.cursor_row > 11
        await pilot.press("down")
        assert table.cursor_row > 12


async def test_tab_cycles_panes_through_the_engine(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("tab")
        assert app.focused.id == "detail"
        await pilot.press("tab")
        assert app.focused.id == "board"
        await pilot.press("shift+tab")
        assert app.focused.id == "detail"


async def test_pane_moves(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("ctrl+w", "l")
        assert app.focused.id == "detail"
        await pilot.press("ctrl+w", "h")
        assert app.focused.id == "board"
        await pilot.press("space", "w", "l")
        assert app.focused.id == "detail"
        await pilot.press("h")
        assert app.focused.id == "board"
        await pilot.press("l")
        assert app.focused.id == "detail"


async def test_detail_scrolls_with_motions(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        detail = app.query_one(VerticalScroll)
        markdown = app.query_one(Markdown)
        await wait_for(
            pilot,
            lambda: "Loading" not in markdown.source and detail.max_scroll_y > 20,
        )
        await pilot.press("l", "3", "j")
        assert detail.scroll_y == 3
        await pilot.press("G")
        assert detail.scroll_y == detail.max_scroll_y
        await pilot.press("g", "g")
        assert detail.scroll_y == 0
        await pilot.press("ctrl+d")
        assert detail.scroll_y > 3


async def test_which_key_waits_for_its_delay(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "WHICH_KEY_DELAY", 60)
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("ctrl+w")
        assert not app.query_one(WhichKey).display
        assert "<C-w>" in mode_line(app)


async def test_which_key_shows_then_pending_times_out(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        which_key = app.query_one(WhichKey)
        started = time.monotonic()
        await pilot.press("ctrl+w")
        await wait_for(pilot, lambda: which_key.display)
        assert time.monotonic() - started >= WHICH_KEY_DELAY
        assert "board pane" in str(which_key.render())
        await wait_for(pilot, lambda: not which_key.display)
        assert time.monotonic() - started >= PENDING_TIMEOUT
        assert app.keys.pending == ""
        assert "<C-w>" not in mode_line(app)


async def test_escape_cancels_prefix(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("ctrl+w")
        await wait_for(pilot, lambda: app.query_one(WhichKey).display)
        await pilot.press("escape")
        assert not app.query_one(WhichKey).display
        assert app.keys.pending == ""
        assert app.focused.id == "board"


async def test_mode_line_tracks_state(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("j")
        line = mode_line(app)
        assert line.startswith("NORMAL │ board │ PRE-2")
        assert "last: j" in line
        await pilot.press("ctrl+w", "l")
        assert "detail" in mode_line(app)


async def test_modal_screen_keeps_its_keys(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        table = await loaded(app, pilot)
        await pilot.press("x")
        modal_input = app.screen.query_one(Input)
        await pilot.press("j", "g", "x")
        assert modal_input.value == "jgx"
        await pilot.press("escape")
        assert app.screen is app.screen_stack[0]
        assert table.cursor_row == 0


async def test_keymap_override_and_error(make_app) -> None:
    app = make_app('[keys]\ndown = ["n"]\nnope = ["z"]\n')
    warnings: list[str] = []
    app.notify = lambda message, **_: warnings.append(message)
    async with app.run_test() as pilot:
        table = await loaded(app, pilot)
        await pilot.press("n")
        assert table.cursor_row == 1
        await pilot.press("j")
        assert table.cursor_row == 1
        assert any("nope" in warning for warning in warnings)


async def test_every_command_has_a_handler(make_app) -> None:
    app = make_app()
    assert set(app.handlers) == {command.id for command in COMMANDS}


async def test_detail_shows_issue(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("j")
        markdown = app.query_one(Markdown)
        await wait_for(pilot, lambda: "PRE-2" in markdown.source)


def capture_notes(app: BuildBananasApp) -> list[str]:
    notes: list[str] = []
    app.notify = lambda message, **_: notes.append(message)
    return notes


async def test_command_line_takes_keys_and_escape_restores_focus(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        table = await loaded(app, pilot)
        await pilot.press("ctrl+w", "l", "colon")
        command_line = app.query_one(CommandLine)
        assert command_line.is_open
        assert mode_line(app).startswith("COMMAND")
        await pilot.press("j", "k", "G")
        assert command_line.query_one(Input).value == "jkG"
        assert table.cursor_row == 0
        await pilot.press("escape")
        assert not command_line.is_open
        assert app.focused.id == "detail"
        assert mode_line(app).startswith("NORMAL")


async def test_command_line_runs_a_command_with_its_argument(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, str]] = []

    async def reject(api_key: str, issue: Issue, comment: str) -> None:
        sent.append((issue.identifier, comment))

    monkeypatch.setattr(app_module, "reject", reject)
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"rej needs tests", "enter")
        await wait_for(pilot, lambda: bool(sent))
        assert sent == [("PRE-1", "needs tests")]
        assert not app.query_one(CommandLine).is_open
        assert app.screen is app.screen_stack[0]
        assert app.focused.id == "board"


async def test_command_line_reports_unknown_names(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"nope", "enter")
        assert notes == ["Not a command: nope"]
        await pilot.press("colon", "enter")
        assert notes == ["Not a command: nope"]
        assert app.focused.id == "board"


async def test_command_line_quits(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        exits: list[bool] = []
        app.exit = lambda *_, **__: exits.append(True)
        await pilot.press("colon", "q", "enter")
        assert exits == [True]


async def test_clicking_away_closes_the_command_line(make_app) -> None:
    app = make_app()
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("colon")
        await pilot.click("#detail")
        assert not app.query_one(CommandLine).is_open
        assert app.focused.id == "detail"
        assert mode_line(app).startswith("NORMAL │ detail")


async def test_unavailable_command_shows_why(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        await pilot.press("s")
        assert "BUILDBANANAS_REPO" in notes[-1]
        await pilot.press("j", "x")
        assert notes[-1] == "PRE-2 is not waiting at a gate (Todo)"
        assert app.screen is app.screen_stack[0]


async def test_which_key_dims_unavailable_commands(make_app) -> None:
    app = make_app('[keys]\napprove = ["<Space>a"]\n')
    async with app.run_test() as pilot:
        await loaded(app, pilot)
        which_key = app.query_one(WhichKey)

        def approve_style() -> str:
            text = which_key.content
            line = next(s for s in text.split() if "approve" in s.plain)
            return str(line.spans[0].style) if line.spans else ""

        await pilot.press("space")
        await wait_for(pilot, lambda: which_key.display)
        assert approve_style() == ""
        await pilot.press("escape", "j", "space")
        await wait_for(pilot, lambda: which_key.display)
        assert approve_style() == "dim"
