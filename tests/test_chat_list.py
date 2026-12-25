from pathlib import Path

from bananad_harness import state_root
from conftest import issue, wait_for
from test_app_keys import loaded, status_line

from buildbananas.state.chat_files import ChatRecord, save_chat
from buildbananas.ui.widgets.chat_list import ChatListScreen, chat_row

NOW = 1_000_000.0


def entry(**fields) -> dict:
    return {
        "console": False,
        "identifier": "PRE-489",
        "stage": "design",
        "title": "Chat list panel",
        "live": False,
        "open": False,
        "spent_usd": 0.5,
        "updated_at": NOW - 3 * 3600,
        **fields,
    }


def test_a_row_has_the_task_its_stage_how_long_ago_and_its_title() -> None:
    assert chat_row(entry(), NOW).plain == "  PRE-489  design  3h   Chat list panel"


def test_a_running_agent_has_a_dot_and_the_open_chat_says_so() -> None:
    assert chat_row(entry(live=True), NOW).plain.startswith("● PRE-489")
    assert "open Chat list panel" in chat_row(entry(open=True), NOW).plain


def test_the_console_row_has_no_task_stage_or_time_when_it_never_ran() -> None:
    row = chat_row(entry(console=True, identifier=None, updated_at=None), NOW)
    assert row.plain == "  console" + " " * 15 + "talks across every task"


async def test_gc_lists_the_chats_and_enter_opens_the_chosen_one(
    make_app, tmp_path: Path
) -> None:
    save_chat(
        state_root(tmp_path), "PRE-336", "design", ChatRecord("s", None, 1.0, 1.0)
    )
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        screen = app.project_screen
        opened: list[tuple] = []
        screen.open_chat_on = lambda issue: opened.append(("chat", issue.identifier))
        screen.open_console = lambda arg: opened.append(("console", arg))

        await pilot.press("g", "c")
        await wait_for(pilot, lambda: isinstance(app.screen, ChatListScreen))
        assert status_line(app).startswith("CHATS")
        assert [e["identifier"] for e in app.screen.entries] == ["PRE-336", None]

        await pilot.press("enter")
        await wait_for(pilot, lambda: not isinstance(app.screen, ChatListScreen))
        assert status_line(app).startswith("NORMAL")
        assert opened == [("chat", "PRE-336")]


async def test_choosing_the_console_row_opens_the_console(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        opened: list[tuple] = []
        app.project_screen.open_console = lambda arg: opened.append(("console", arg))

        await pilot.press("g", "c")
        await wait_for(pilot, lambda: isinstance(app.screen, ChatListScreen))
        await pilot.press("enter")
        await wait_for(pilot, lambda: not isinstance(app.screen, ChatListScreen))

        assert opened == [("console", None)]


async def test_escape_closes_the_list_and_opens_nothing(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        opened: list[tuple] = []
        app.project_screen.open_console = lambda arg: opened.append(arg)

        await pilot.press("g", "c")
        await wait_for(pilot, lambda: isinstance(app.screen, ChatListScreen))
        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(app.screen, ChatListScreen))

        assert status_line(app).startswith("NORMAL")
        assert opened == []


async def test_a_title_longer_than_the_list_ends_in_an_ellipsis(
    make_app, tmp_path: Path
) -> None:
    long = issue(336, "A title that is far too long for the list " * 4, "design")
    save_chat(
        state_root(tmp_path), "PRE-336", "design", ChatRecord("s", None, 1.0, 1.0)
    )
    app = make_app(issues=[long])
    async with app.run_test(size=(100, 30)) as pilot:
        await loaded(app, pilot)

        await pilot.press("g", "c")
        await wait_for(pilot, lambda: isinstance(app.screen, ChatListScreen))
        await wait_for(pilot, lambda: app.screen.fitted > 0)

        row = app.screen.options.get_option_at_index(0).prompt
        assert row.cell_len <= app.screen.fitted
        assert row.plain.endswith("…")
