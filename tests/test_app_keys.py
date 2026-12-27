import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
from bananad_harness import served, state_root
from conftest import NOW, SAMPLE, issue, job, wait_for
from textual import events
from textual.widgets import Input, Markdown, OptionList, Static

from buildbananas.bananad.client import NOT_RUNNING, Client
from buildbananas.core.commands import COMMANDS
from buildbananas.core.models import Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import tasks as tasks_module
from buildbananas.services.jobs import JobControlError
from buildbananas.services.linear import LinearError
from buildbananas.services.worktree import WorktreeError
from buildbananas.state import job_files
from buildbananas.state.store import Filter
from buildbananas.ui import keyed_screen as keyed_module
from buildbananas.ui import project_screen as screen_module
from buildbananas.ui.app import BuildBananasApp
from buildbananas.ui.board_rows import DoneRow, GroupRow, TaskRow
from buildbananas.ui.keyed_screen import (
    CANCELLED,
    PENDING_TIMEOUT,
    WHICH_KEY_DELAY,
)
from buildbananas.ui.widgets import toast as toast_module
from buildbananas.ui.widgets.action_menu import ActionMenuScreen
from buildbananas.ui.widgets.board import Board
from buildbananas.ui.widgets.command_line import CommandLine
from buildbananas.ui.widgets.decide_view import ActionLine, DecideView
from buildbananas.ui.widgets.detail import DECIDE, LOG, TASK
from buildbananas.ui.widgets.help_screen import NO_MATCH, HelpScreen, HelpTable
from buildbananas.ui.widgets.status_line import StatusLine
from buildbananas.ui.widgets.toast import ToastBar
from buildbananas.ui.widgets.which_key import WhichKey

MANY = [
    issue(
        n,
        f"Task {n}",
        "design",
        *(("In Review", "started") if n == 1 else ("Todo", "unstarted")),
        description="line\n\n" * 80,
    )
    for n in range(1, 41)
]
LAST_ROW = len(MANY) + 2


async def loaded(app: BuildBananasApp, pilot) -> Board:
    board = app.project_screen.query_one(Board)
    await wait_for(pilot, lambda: board.issue is not None)
    await wait_for(pilot, lambda: not any(w.is_running for w in app.workers))
    return board


def status_line(app: BuildBananasApp) -> str:
    return str(app.project_screen.query_one(StatusLine).render()).strip()


def selected(board: Board) -> str:
    return board.row.key if board.row else ""


def capture_notes(app: BuildBananasApp) -> list[str]:
    notes: list[str] = []
    app.notify = lambda message, **_: notes.append(message)
    return notes


def question(app: BuildBananasApp) -> str:
    return str(app.question.query_one("#question-text", Static).render())


def record_approvals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    approved: list[str] = []

    async def approve(api_key: str, workflow: Workflow, issue: Issue) -> str:
        approved.append(issue.identifier)
        return "build"

    monkeypatch.setattr(tasks_module, "approve", approve)
    return approved


def record_rejects(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []

    async def reject(
        api_key: str, workflow: Workflow, issue: Issue, comment: str
    ) -> str:
        sent.append((issue.identifier, comment))
        return issue.stage

    monkeypatch.setattr(tasks_module, "reject", reject)
    return sent


async def test_vim_motions_move_the_board(make_app) -> None:
    app = make_app(issues=MANY)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        assert board.cursor == 1
        await pilot.press("j", "j")
        assert board.cursor == 4
        await pilot.press("k", "k")
        assert board.cursor == 1
        await pilot.press("G")
        assert board.cursor == LAST_ROW
        await pilot.press("g", "g")
        assert board.cursor == 0
        await pilot.press("5", "j")
        assert board.cursor == 5
        await pilot.press("1", "2", "G")
        assert board.cursor == 11
        await pilot.press("ctrl+d")
        assert board.cursor > 11
        cursor = board.cursor
        await pilot.press("down")
        assert board.cursor == cursor + 1


async def test_board_scrolls_to_keep_the_cursor_visible(make_app) -> None:
    app = make_app(issues=MANY)
    async with app.run_test(size=(120, 20)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("G")
        await wait_for(pilot, lambda: board.scroll_y > 0)
        height = board.scrollable_content_region.height
        assert board.scroll_y <= board.cursor < board.scroll_y + height


async def test_tab_cycles_panes_through_the_engine(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("tab")
        assert app.project_screen.focused_pane() == "detail"
        await pilot.press("tab")
        assert app.project_screen.focused_pane() == "board"
        await pilot.press("shift+tab")
        assert app.project_screen.focused_pane() == "detail"


async def test_the_status_line_hints_the_keys_of_the_pane(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(160, 30)) as pilot:
        await loaded(app, pilot)
        assert "j move · l open · o new · / filter" in status_line(app)
        await pilot.press("ctrl+w", "l")
        assert "j scroll · h back · L tab" in status_line(app)


async def test_pane_moves(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("ctrl+w", "l")
        assert app.project_screen.focused_pane() == "detail"
        await pilot.press("ctrl+w", "h")
        assert app.project_screen.focused_pane() == "board"
        await pilot.press("space", "w", "l")
        assert app.project_screen.focused_pane() == "detail"
        await pilot.press("h")
        assert app.project_screen.focused_pane() == "board"
        await pilot.press("l")
        assert app.project_screen.focused_pane() == "detail"
        await pilot.press("space", "1")
        assert app.project_screen.focused_pane() == "board"
        await pilot.press("space", "2")
        assert app.project_screen.focused_pane() == "detail"


async def test_detail_scrolls_with_motions(make_app) -> None:
    app = make_app(issues=MANY)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        body = app.project_screen.detail.body
        await pilot.press("L")
        await wait_for(pilot, lambda: body.max_scroll_y > 20)
        await pilot.press("l", "3", "j")
        assert body.scroll_y == 3
        await pilot.press("G")
        assert body.scroll_y == body.max_scroll_y
        await pilot.press("g", "g")
        assert body.scroll_y == 0
        await pilot.press("ctrl+d")
        assert body.scroll_y > 3


async def test_which_key_waits_for_its_delay(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keyed_module, "WHICH_KEY_DELAY", 60)
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("ctrl+w")
        assert not app.project_screen.query_one(WhichKey).display
        assert "<C-w>" in status_line(app)


async def test_which_key_shows_then_pending_times_out(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        which_key = app.project_screen.query_one(WhichKey)
        started = time.monotonic()
        await pilot.press("ctrl+w")
        await wait_for(pilot, lambda: which_key.display)
        assert time.monotonic() - started >= WHICH_KEY_DELAY
        assert "task list" in str(which_key.render())
        await wait_for(pilot, lambda: not which_key.display)
        assert time.monotonic() - started >= PENDING_TIMEOUT
        assert app.keys.pending == ""
        assert "<C-w>" not in status_line(app)


async def test_escape_cancels_prefix(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("ctrl+w", "l", "ctrl+w")
        await wait_for(pilot, lambda: app.project_screen.query_one(WhichKey).display)
        await pilot.press("escape")
        assert not app.project_screen.query_one(WhichKey).display
        assert app.keys.pending == ""
        assert app.project_screen.focused_pane() == "detail"


async def test_key_timers_end_with_the_widgets(make_app) -> None:
    # Shutdown removes the widgets before the app's own timers stop.
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("space")
        await app.project_screen.query_one(WhichKey).remove()
        await pilot.pause(WHICH_KEY_DELAY + 0.2)


async def test_saving_and_polling_end_with_the_widgets(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(screen_module, "VIEW_SAVE_INTERVAL", 0.001)
    monkeypatch.setattr(screen_module, "JOB_POLL_INTERVAL", 0.001)
    for _ in range(3):
        app = make_app()
        async with app.run_test(size=(120, 30)) as pilot:
            await loaded(app, pilot)


async def test_status_line_tracks_state(make_app) -> None:
    app = make_app(issues=MANY)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("j", "j")
        assert status_line(app).split()[:2] == ["NORMAL", "PRE-2"]
        await pilot.press("ctrl+w", "l", "space")
        line = status_line(app)
        assert line.split()[:2] == ["NORMAL", "PRE-2"]
        assert "<Space>" in line
        assert line.endswith("? help")


async def test_reject_asks_for_a_note(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_rejects(monkeypatch)
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("x")
        assert question(app) == "Send PRE-336 back to design with this note:"
        await pilot.press("j", "g", "x", "y")
        assert app.question.field.value == "jgxy"
        await pilot.press("escape")
        assert app.question is None
        assert selected(board) == "PRE-336"
        assert notes == [CANCELLED]
        await pilot.press("x", "enter")
        assert app.question is None
        assert notes == [CANCELLED, CANCELLED]
        await pilot.pause()
        assert sent == []


async def test_reject_note_is_its_own_confirm(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_rejects(monkeypatch)
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("x", *"needs tests", "enter")
        await wait_for(pilot, lambda: bool(sent))
        assert sent == [("PRE-336", "needs tests")]
        assert app.question is None
        assert app.project_screen.focused_pane() == "board"


def record_creates(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []

    async def create_issue(
        api_key: str, workflow: Workflow, title: str, description: str = ""
    ) -> str:
        sent.append((workflow.project, title))
        return "PRE-500"

    monkeypatch.setattr(tasks_module, "create_issue", create_issue)
    return sent


def record_statuses(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []

    async def set_status(api_key: str, issue: Issue, status: str) -> None:
        sent.append((issue.identifier, status))

    monkeypatch.setattr(tasks_module, "set_status", set_status)
    return sent


async def test_o_asks_for_a_title_and_creates_the_task(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_creates(monkeypatch)
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("o")
        assert question(app) == "New design task, Todo, titled:"
        await pilot.press("escape")
        assert notes == [CANCELLED]
        await pilot.press("o", *"Fix the login", "enter")
        await wait_for(pilot, lambda: len(notes) == 2)
        assert sent == [("Agent Workflow Harness", "Fix the login")]
        assert notes[-1] == "Created PRE-500: Fix the login"
        assert app.project_screen.focused_pane() == "board"


def serve_new_task(monkeypatch: pytest.MonkeyPatch) -> list[Issue]:
    """Linear's tasks, where a created task shows up on the next fetch."""
    tasks = list(SAMPLE)

    async def create_issue(
        api_key: str, workflow: Workflow, title: str, description: str = ""
    ) -> str:
        tasks.append(issue(500, title, "design", updated_at="2025-12-02T10:05:00Z"))
        return "PRE-500"

    monkeypatch.setattr(tasks_module, "create_issue", create_issue)
    return tasks


async def test_a_new_task_gets_the_cursor_even_in_a_folded_group(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(issues=serve_new_task(monkeypatch))
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("z", "M")
        await pilot.press("o", *"Fix it", "enter")
        await wait_for(pilot, lambda: selected(board) == "PRE-500")
        assert notes[-1] == "Created PRE-500: Fix it"
        assert (
            app.project_screen.highlighted_issue()
            is app.project_screen.store.issues["PRE-500"]
        )


async def test_a_new_task_hidden_by_the_filter_says_so(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(issues=serve_new_task(monkeypatch))
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("space", "f", "b")
        before = selected(board)
        await pilot.press("o", *"Fix it", "enter")
        await wait_for(pilot, lambda: "PRE-500" in app.project_screen.store.issues)
        await wait_for(pilot, lambda: notes[-1].startswith("Created"))
        assert notes[-1] == "Created PRE-500: Fix it (hidden by the filter)"
        assert selected(board) == before


async def test_new_from_the_command_line_asks_yes_or_no(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_creates(monkeypatch)
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"new Fix it", "enter")
        await wait_for(pilot, lambda: app.question is not None)
        assert question(app) == 'New design task, Todo: "Fix it"?'
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(sent))
        assert sent == [("Agent Workflow Harness", "Fix it")]


async def test_dd_asks_then_cancels_the_task(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_statuses(monkeypatch)
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("d", "d")
        assert question(app) == "Close PRE-336? Sets Canceled."
        await pilot.press("n")
        await pilot.pause()
        assert sent == []
        await pilot.press("d", "d", "y")
        await wait_for(pilot, lambda: bool(sent))
        assert sent == [("PRE-336", "Canceled")]
        await wait_for(pilot, lambda: notes[-1] != CANCELLED)
        assert notes[-1] == "PRE-336 closed (Canceled)"


def agent_on_336(monkeypatch: pytest.MonkeyPatch, stops: bool) -> list[str]:
    """PRE-336's agent runs until it is stopped, or for good when `stops` is False."""
    stopped: list[str] = []

    async def cancel_job(root, identifier: str, reason: str = "cancelled") -> None:
        stopped.append(reason)

    async def read_jobs(root, stall_minutes: int) -> dict:
        running = not (stops and stopped)
        return {"PRE-336": job("PRE-336", "running")} if running else {}

    monkeypatch.setattr(tasks_module, "cancel_job", cancel_job)
    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    monkeypatch.setattr(tasks_module, "STOP_POLL_SECONDS", 0.01)
    return stopped


async def test_dd_stops_a_running_agent_before_closing_the_task(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = agent_on_336(monkeypatch, stops=True)
    app = make_app()
    sent: list[tuple[str, str, bool]] = []

    async def set_status(api_key: str, issue: Issue, status: str) -> None:
        busy = served(app).service.store.busy
        sent.append((issue.identifier, status, issue.identifier in busy))

    monkeypatch.setattr(tasks_module, "set_status", set_status)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await wait_for(pilot, lambda: "PRE-336" in app.project_screen.store.busy)
        await select_task(pilot, board, "PRE-336")
        await pilot.press("d", "d")
        assert question(app) == (
            "Close PRE-336?\n\n1. Stop its agent and wait for it to end\n"
            "2. Set Canceled"
        )
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(sent))
        assert stopped == ["stopped to close the task"]
        assert sent == [("PRE-336", "Canceled", False)]
        await wait_for(pilot, lambda: notes[-1].startswith("PRE-336 closed"))
        assert "Stopping the agent on PRE-336, then closing it…" in notes


async def test_an_agent_that_does_not_stop_leaves_the_task_open(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_on_336(monkeypatch, stops=False)
    monkeypatch.setattr(tasks_module, "STOP_WAIT_SECONDS", 0.05)
    sent = record_statuses(monkeypatch)
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await wait_for(pilot, lambda: "PRE-336" in app.project_screen.store.busy)
        await select_task(pilot, board, "PRE-336")
        await pilot.press("d", "d", "y")
        await wait_for(pilot, lambda: "did not stop" in notes[-1])
        assert notes[-1] == (
            "The agent on PRE-336 did not stop within 0s, so PRE-336 was not closed"
        )
        assert sent == []
        assert app.project_screen.context().finishing == frozenset()


def gate_design_steps(
    monkeypatch: pytest.MonkeyPatch, issues: list[Issue]
) -> tuple[list[str], list[tuple[str, str]]]:
    """Approving moves the task to build in `issues`, as Linear would."""
    approved: list[str] = []
    started: list[tuple[str, str]] = []

    async def approve(api_key: str, workflow: Workflow, task: Issue) -> str:
        approved.append(task.identifier)
        at = next(i for i, t in enumerate(issues) if t.identifier == task.identifier)
        issues[at] = replace(
            task, status="In Progress", labels=("stage: build", "Feature")
        )
        return "build"

    async def start_job(root, repo: str, task: Issue) -> None:
        started.append((task.identifier, task.stage))

    monkeypatch.setattr(tasks_module, "approve", approve)
    monkeypatch.setattr(tasks_module, "start_job", start_job)
    return approved, started


async def test_s_on_a_design_at_the_gate_approves_and_starts_the_build(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    issues = list(SAMPLE)
    approved, started = gate_design_steps(monkeypatch, issues)
    app = make_app(issues=issues)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("s")
        assert question(app) == (
            "Approve the design of PRE-336 and start the build?\n\n"
            "1. Approve: design → build\n2. Start the builder"
        )
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(started))
        assert approved == ["PRE-336"]
        assert started == [("PRE-336", "build")]
        await wait_for(pilot, lambda: notes[-1].startswith("PRE-336:"))
        assert notes[-1] == "PRE-336: approved the design, started the builder"


async def test_a_failed_step_says_where_it_stopped(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    issues = list(SAMPLE)
    approved, _ = gate_design_steps(monkeypatch, issues)

    async def start_job(root, repo: str, task: Issue) -> None:
        raise JobControlError("Could not start PRE-336: no systemd")

    monkeypatch.setattr(tasks_module, "start_job", start_job)
    app = make_app(issues=issues)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("s", "y")
        await wait_for(pilot, lambda: notes[-1].startswith("Stopped"))
        assert notes[-1] == (
            "Stopped at step 2 of 2 (Start the builder): Could not start PRE-336: "
            "no systemd. Done before it: approved the design."
        )
        assert approved == ["PRE-336"]
        assert app.project_screen.context().finishing == frozenset()


async def test_approve_asks_and_only_y_allows(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved = record_approvals(monkeypatch)
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        for answer in ("n", "escape", "enter", "a", "j", "Y"):
            await pilot.press("a")
            assert question(app) == (
                "Approve PRE-336: design → build, status In Progress?"
            )
            assert status_line(app).startswith("CONFIRM")
            await pilot.press(answer)
            assert app.question is None
            assert status_line(app).split()[:2] == ["NORMAL", "PRE-336"]
            assert notes[-1] == CANCELLED
        await pilot.pause()
        assert approved == []
        assert app.project_screen.focused_pane() == "board"
        await pilot.press("a", "y")
        await wait_for(pilot, lambda: bool(approved))
        assert approved == ["PRE-336"]


async def test_the_question_is_a_dialog_in_the_middle(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("a")
        await pilot.pause()
        box = app.question.query_one("#question-box").region
        left, right = box.x, 120 - box.right
        top, bottom = box.y, 30 - box.bottom
        assert abs(left - right) <= 1
        assert abs(top - bottom) <= 1


async def test_a_resize_under_the_question_still_lays_out_the_workspace(
    make_app,
) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("a")
        await pilot.resize_terminal(80, 24)
        await wait_for(
            pilot, lambda: app.project_screen.maximized is app.project_screen.board
        )
        assert app.question is not None
        await pilot.press("n")
        assert app.screen.maximized is app.project_screen.board


async def test_command_line_commands_ask_too(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved = record_approvals(monkeypatch)
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"approve", "enter")
        await wait_for(pilot, lambda: app.question is not None)
        assert approved == []
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(approved))
        assert approved == ["PRE-336"]


async def test_answer_rechecks_the_task(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved = record_approvals(monkeypatch)
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("a")
        moved = [
            replace(i, status="In Progress") if i.identifier == "PRE-336" else i
            for i in SAMPLE
        ]
        app.project_screen.store.set_issues(moved, "live", time.time())
        await pilot.press("y")
        await pilot.pause()
        assert notes[-1] == "PRE-336 is not waiting at a gate (In Progress)"
        assert approved == []


async def test_clicks_do_not_reach_the_board_while_asking(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("a")
        await pilot.click(offset=(5, 3))
        assert app.question is not None
        assert selected(board) == "PRE-336"
        await pilot.press("n")
        assert app.question is None


async def test_run_asks_before_starting_an_agent(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    async def start_job(root, repo: str, task: Issue) -> None:
        started.append(task.identifier)

    monkeypatch.setattr(tasks_module, "start_job", start_job)
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("j", "j", "j", "j", "j", "s")
        assert question(app) == "Run the designer on PRE-364? Sets In Progress."
        await pilot.press("n")
        await pilot.pause()
        assert notes[-1] == CANCELLED
        assert app.project_screen.store.jobs == {}
        await pilot.press("s", "y")
        await wait_for(pilot, lambda: bool(started))
        assert started == ["PRE-364"]


async def test_enter_on_a_task_lists_its_actions_and_runs_one(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("j", "j", "j", "j", "j", "enter")
        menu = app.screen
        assert isinstance(menu, ActionMenuScreen)
        ids = [command.id for command, _ in menu.entries]
        assert "run" in ids and "approve" not in ids
        assert app.project_screen.keys.mode.value == "MENU"
        await pilot.press(*["j"] * ids.index("run"), "enter")
        await pilot.pause()
        await pilot.pause()
        assert question(app) == "Run the designer on PRE-364? Sets In Progress."
        assert app.project_screen.keys.mode.value == "CONFIRM"


async def test_a_click_on_an_action_runs_it(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("j", "j", "j", "j", "j", "enter")
        ids = [command.id for command, _ in app.screen.entries]
        await pilot.click(OptionList, offset=(4, ids.index("run")))
        await pilot.pause()
        await pilot.pause()
        assert question(app) == "Run the designer on PRE-364? Sets In Progress."


async def test_escape_closes_the_action_menu_and_runs_nothing(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("j", "j", "j", "j", "j", "enter", "escape")
        await pilot.pause()
        assert not isinstance(app.screen, ActionMenuScreen)
        assert app.project_screen.keys.mode.value == "NORMAL"
        assert app.project_screen.store.jobs == {}


async def test_without_bananad_the_tui_says_how_to_start_it(tmp_path: Path) -> None:
    async def connect() -> Client:
        raise FileNotFoundError("no socket")

    app = BuildBananasApp(str(tmp_path), connect, state_root=tmp_path / "state")
    exits: list[dict] = []
    app.exit = lambda *args, **kwargs: exits.append(kwargs)
    async with app.run_test(size=(120, 30)) as pilot:
        await wait_for(pilot, lambda: bool(exits))
    assert exits == [{"return_code": 1, "message": NOT_RUNNING}]


async def test_keymap_override_and_error(make_app) -> None:
    app = make_app('[keys]\ndown = ["n"]\nnope = ["z"]\n')
    warnings = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("n")
        assert board.cursor == 2
        await pilot.press("j")
        assert board.cursor == 2
        assert any("nope" in warning for warning in warnings)


def help_screen(app: BuildBananasApp) -> HelpScreen | None:
    return app.screen if isinstance(app.screen, HelpScreen) else None


@pytest.mark.parametrize("close", ["q", "escape", "question_mark"])
async def test_help_opens_and_closes(make_app, close: str) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("ctrl+w", "l", "question_mark")
        assert help_screen(app) is not None
        assert status_line(app).startswith("HELP")
        await pilot.press("j", "G", "x")
        assert selected(board) == "PRE-336"
        await pilot.press(close)
        assert help_screen(app) is None
        assert status_line(app).startswith("NORMAL")
        assert app.project_screen.focused_pane() == "detail"
        await pilot.press("j")
        assert selected(board) == "PRE-336"


async def test_help_from_the_command_line(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", "h", "enter")
        assert help_screen(app) is not None
        await pilot.press("q")
        assert help_screen(app) is None
        assert app.project_screen.focused_pane() == "board"


async def test_help_scrolls(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 20)) as pilot:
        await loaded(app, pilot)
        await pilot.press("question_mark")
        screen = help_screen(app)
        assert screen is not None
        body = screen.body
        assert body.max_scroll_y > 2
        await pilot.press("j", "j")
        assert body.scroll_y == 2
        await pilot.press("k")
        assert body.scroll_y == 1
        await pilot.press("G")
        assert body.scroll_y == body.max_scroll_y
        await pilot.press("g")
        assert body.scroll_y == 0
        await pilot.press("ctrl+d")
        assert body.scroll_y > 1


def help_rows(screen: HelpScreen) -> list[str]:
    return [
        row.description
        for section in screen.query_one(HelpTable).sections
        for row in section.rows
    ]


async def test_help_search(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("question_mark", "slash", *"zoom")
        screen = help_screen(app)
        assert screen is not None
        assert help_rows(screen) == [
            "zoom pane, or unzoom",
            "unzoom, back, clear filter",
        ]
        # Letters that close the help or scroll it are typed while searching.
        await pilot.press("backspace", *"m q", "enter")
        assert help_rows(screen) == []
        assert screen.query_one(HelpTable).render().plain == NO_MATCH
        # / goes back to the search and keeps what was typed.
        await pilot.press("slash", "backspace", "backspace")
        assert screen.search.value == "zoom"
        await pilot.press("enter", "j")
        assert screen.search.value == "zoom"
        assert len(help_rows(screen)) == 2
        await pilot.press("escape")
        assert len(help_rows(screen)) > 2
        assert not screen.query_one("#help-search").display
        await pilot.press("escape")
        assert help_screen(app) is None
        assert app.project_screen.focused_pane() == "board"


async def test_every_command_has_a_handler(make_app) -> None:
    app = make_app()
    handled = set(app.project_screen.handlers) | set(app.overview.handlers)
    assert handled == {command.id for command in COMMANDS}


async def test_detail_shows_issue(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("j")
        head = app.project_screen.detail.query_one("#detail-head", Static)
        assert "Per-task chat in the TUI" in str(head.render())
        await pilot.press("L")
        markdown = app.project_screen.detail.query_one(Markdown)
        await wait_for(pilot, lambda: "PRE-371" in markdown.source)


async def test_command_line_takes_keys_and_escape_restores_focus(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("ctrl+w", "l", "colon")
        command_line = app.project_screen.query_one(CommandLine)
        assert command_line.is_open
        assert status_line(app).startswith("COMMAND")
        await pilot.press("j", "k", "G")
        assert command_line.query_one(Input).value == "jkG"
        assert selected(board) == "PRE-336"
        await pilot.press("escape")
        assert not command_line.is_open
        assert app.project_screen.focused_pane() == "detail"
        assert status_line(app).startswith("NORMAL")


async def test_command_line_runs_a_command_with_its_argument(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_rejects(monkeypatch)
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"rej needs tests", "enter")
        await wait_for(pilot, lambda: app.question is not None)
        assert question(app) == 'Send PRE-336 back to design with "needs tests"?'
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(sent))
        assert sent == [("PRE-336", "needs tests")]
        assert not app.project_screen.query_one(CommandLine).is_open
        assert app.screen is app.project_screen
        assert app.project_screen.focused_pane() == "board"


async def test_command_line_reports_unknown_names(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"nope", "enter")
        assert notes == ["Not a command: nope"]
        await pilot.press("colon", "enter")
        assert notes == ["Not a command: nope"]
        assert app.project_screen.focused_pane() == "board"


async def test_quitting_asks_first(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        exits: list[bool] = []
        app.exit = lambda *_, **__: exits.append(True)
        for answer in ("q", "n", "escape"):
            await pilot.press("q")
            assert question(app) == "Quit buildbananas? Agents keep running."
            await pilot.press(answer)
            assert app.question is None
        assert exits == []
        await pilot.press("q", "y")
        assert exits == [True]
        await pilot.press("colon", "q", "enter", "y")
        assert exits == [True, True]


async def test_clicking_away_closes_the_command_line(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon")
        await pilot.click("#detail-body")
        assert not app.project_screen.query_one(CommandLine).is_open
        assert app.project_screen.focused_pane() == "detail"
        assert status_line(app).startswith("NORMAL")


async def test_clicking_a_row_selects_it(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.click("#board", offset=(5, 3))
        assert selected(board) == "PRE-371"


async def test_unavailable_command_shows_why(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("j", "j", "j", "j", "x")
        assert notes[-1] == "PRE-391 is not waiting at a gate (In Progress)"
        assert app.screen is app.project_screen


async def test_which_key_dims_unavailable_commands(make_app) -> None:
    app = make_app('[keys]\napprove = ["<Space>a"]\n')
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        which_key = app.project_screen.query_one(WhichKey)

        def approve_style() -> str:
            text = which_key.content
            line = next(s for s in text.split() if "approve" in s.plain)
            return str(line.spans[0].style) if line.spans else ""

        await pilot.press("space")
        await wait_for(pilot, lambda: which_key.display)
        assert approve_style() == ""
        await pilot.press("escape", "j", "j", "space")
        await wait_for(pilot, lambda: which_key.display)
        assert approve_style() == "dim"


async def test_board_groups_by_what_you_do_next(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        assert [row.key for row in board.rows] == [
            "group:needs you",
            "PRE-336",
            "PRE-371",
            "gap:todo",
            "group:todo",
            "PRE-304",
            "PRE-391",
            "PRE-364",
            "PRE-390",
            "gap:done",
            "done",
        ]


async def test_the_cursor_steps_over_the_gap_between_groups(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("j")
        assert selected(board) == "PRE-371"
        await pilot.press("j")
        assert selected(board) == "group:todo"
        await pilot.press("k")
        assert selected(board) == "PRE-371"
        await pilot.press("3", "j")
        assert selected(board) == "PRE-304"
        await pilot.click("#board", offset=(5, 4))
        assert selected(board) == "PRE-304"


async def test_group_jumps_and_summary(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        markdown = app.project_screen.detail.query_one(Markdown)
        await pilot.press("right_curly_bracket")
        assert selected(board) == "group:todo"
        await wait_for(pilot, lambda: markdown.source == "# Todo\n\n4 tasks")
        assert app.project_screen.detail.border_title == "Todo"
        await pilot.press("2", "right_curly_bracket")
        assert selected(board) == "done"
        await pilot.press("left_curly_bracket")
        assert selected(board) == "group:todo"
        assert app.project_screen.highlighted_issue() is None


async def test_enter_folds_a_group_and_opens_done(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("right_curly_bracket", "enter")
        assert selected(board) == "group:todo"
        assert isinstance(board.row, GroupRow) and board.row.folded
        assert "PRE-304" not in [row.key for row in board.rows]
        assert app.project_screen.focused_pane() == "board"
        await pilot.press("l", "right_curly_bracket")
        assert isinstance(board.row, DoneRow)
        await pilot.press("enter")
        keys = [row.key for row in board.rows]
        assert keys[-3:] == ["done", "PRE-337", "PRE-335"]
        assert selected(board) == "done"
        await pilot.press("j", "z", "a")
        assert selected(board) == "done"
        assert "PRE-337" not in [row.key for row in board.rows]


async def test_n_and_shift_n_open_the_tasks_that_need_you(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("G", "n")
        assert selected(board) == "PRE-336"
        assert app.project_screen.focused_pane() == "detail"
        await pilot.press("n")
        assert selected(board) == "PRE-371"
        await pilot.press("n")
        assert selected(board) == "PRE-336"
        await pilot.press("N")
        assert selected(board) == "PRE-371"
        app.project_screen.store.set_jobs(
            {"PRE-390": job("PRE-390", "stalled", "verify")}
        )
        await pilot.press("n")
        assert selected(board) == "PRE-390"


async def test_n_opens_a_folded_group(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("g", "g", "z", "a")
        assert "PRE-336" not in [row.key for row in board.rows]
        await pilot.press("n")
        assert selected(board) == "PRE-336"


async def test_n_says_when_nothing_needs_you(make_app) -> None:
    app = make_app(issues=SAMPLE[2:])
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("n")
        assert notes == ["Nothing needs you right now"]
        assert app.project_screen.focused_pane() == "board"
        app.project_screen.store.set_issues(SAMPLE, "live", time.time())
        await pilot.press("colon", *"filter setup", "enter", "n")
        assert notes[-1] == "Nothing that matches the filter needs you"
        assert selected(board) == "PRE-304"


async def test_rows_and_the_workspace_show_how_old_a_task_is(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: NOW)
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        assert board.render_line(1).text.rstrip().endswith("review  3h")
        assert app.project_screen.detail.border_subtitle == "3h"
        await pilot.press("L")
        assert "· updated 02 Dec 2025 " in app.project_screen.detail.content()
        app.project_screen.store.set_jobs({"PRE-336": job("PRE-336", "failed")})
        app.project_screen.store.jobs["PRE-336"].state.cost_usd = 1.2
        app.project_screen.detail.show_titles()
        assert app.project_screen.detail.border_subtitle == "3h · $1.20"


async def test_a_decision_moves_on_to_the_next_task_that_needs_you(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    issues = list(SAMPLE)

    async def approve(api_key: str, workflow: Workflow, issue: Issue) -> str:
        index = issues.index(issue)
        issues[index] = replace(issue, status="In Progress")
        return "build"

    monkeypatch.setattr(tasks_module, "approve", approve)
    app = make_app(issues=issues)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("a", "y")
        await wait_for(pilot, lambda: bool(notes))
        assert notes[-1] == "PRE-336 approved, now in build · next: PRE-371"
        assert selected(board) == "PRE-371"
        await pilot.press("a", "y")
        await wait_for(pilot, lambda: len(notes) == 2)
        assert notes[-1] == "PRE-371 approved, now in build · nothing else needs you"
        assert selected(board) == "PRE-371"


def build_at_gate(
    make_app, monkeypatch: pytest.MonkeyPatch, problem: str | None
) -> tuple[BuildBananasApp, list[str], list[str]]:
    """PRE-304's build waits at the gate; the worktree check finds `problem`."""
    checked: list[str] = []

    async def check_handoff(repo: str, identifier: str, handoff: str | None) -> None:
        assert handoff is not None and handoff.startswith("**[builder]**")
        checked.append(identifier)
        if problem:
            raise WorktreeError(problem)

    monkeypatch.setattr(tasks_module, "check_handoff", check_handoff)
    issues = [
        replace(i, status="In Review") if i.identifier == "PRE-304" else i
        for i in SAMPLE
    ]
    app = make_app(issues=issues)
    return app, checked, record_approvals(monkeypatch)


async def select_task(pilot, board: Board, identifier: str) -> None:
    await pilot.press("g", "g")
    for _ in range(len(board.rows)):
        if selected(board) == identifier:
            return
        await pilot.press("j")
    raise AssertionError(f"{identifier} is not on the board")


async def test_approving_a_build_checks_its_worktree(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, checked, approved = build_at_gate(make_app, monkeypatch, None)
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-304")
        await pilot.press("a", "y")
        await wait_for(pilot, lambda: bool(approved))
        assert checked == approved == ["PRE-304"]


async def test_a_build_that_changed_since_its_handoff_is_not_approved(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem = "The worktree of PRE-304 changed since its handoff"
    app, checked, approved = build_at_gate(make_app, monkeypatch, problem)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-304")
        await pilot.press("a", "y")
        await wait_for(pilot, lambda: problem in notes)
        assert checked == ["PRE-304"]
        assert approved == []


def verify_at_gate(
    make_app, monkeypatch: pytest.MonkeyPatch, problem: str | None = None
) -> tuple[BuildBananasApp, list[tuple[str, str]]]:
    """PRE-390's verification waits at the gate; the worktree check finds `problem`."""
    checked: list[tuple[str, str]] = []

    async def check_handoff(
        repo: str, identifier: str, handoff: str | None, changed: str = ""
    ) -> None:
        assert handoff is not None
        checked.append((handoff.split("\n")[0], changed.format(identifier=identifier)))
        if problem:
            raise WorktreeError(problem)

    async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
        return [
            Comment("bot", "**[builder]**\n\nBuilt it.", "2026-12-01T10:00:00Z"),
            Comment("bot", "**[verifier]**\n\nAll good.", "2026-12-01T11:00:00Z"),
        ]

    monkeypatch.setattr(tasks_module, "check_handoff", check_handoff)
    issues = [
        replace(i, status="In Review") if i.identifier == "PRE-390" else i
        for i in SAMPLE
    ]
    app = make_app(issues=issues)
    monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)
    return app, checked


async def test_approving_the_verification_checks_it_and_marks_done(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, checked = verify_at_gate(make_app, monkeypatch)
    approved: list[str] = []

    async def approve(api_key: str, workflow: Workflow, issue: Issue) -> str:
        approved.append(issue.identifier)
        return "Done"

    monkeypatch.setattr(tasks_module, "approve", approve)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-390")
        await pilot.press("a")
        assert question(app) == "Approve PRE-390: verify → Done?"
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(approved))
        assert checked == [
            (
                "**[verifier]**",
                "The worktree of PRE-390 changed since it was verified: send it "
                "back to build with x",
            )
        ]
        await wait_for(pilot, lambda: bool(notes))
        assert notes[-1].startswith("PRE-390 approved, now Done")


async def test_a_verification_whose_worktree_changed_is_not_approved(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    problem = "The worktree of PRE-390 changed since it was verified"
    app, _ = verify_at_gate(make_app, monkeypatch, problem)
    approved = record_approvals(monkeypatch)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-390")
        await pilot.press("a", "y")
        await wait_for(pilot, lambda: problem in notes)
        assert approved == []


async def test_sending_the_verification_back_returns_it_to_build(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = verify_at_gate(make_app, monkeypatch)
    sent: list[tuple[str, str]] = []

    async def reject(
        api_key: str, workflow: Workflow, issue: Issue, comment: str
    ) -> str:
        sent.append((issue.identifier, comment))
        return "build"

    monkeypatch.setattr(tasks_module, "reject", reject)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-390")
        await pilot.press("x")
        assert question(app) == "Send PRE-390 back to build with this note:"
        await pilot.press(*"fix the test", "enter")
        await wait_for(pilot, lambda: bool(notes))
        assert sent == [("PRE-390", "fix the test")]
        assert notes[-1].startswith("PRE-390 sent back to build")


async def test_s_on_a_build_at_the_gate_approves_and_starts_the_verifier(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    issues = [
        replace(i, status="In Review") if i.identifier == "PRE-304" else i
        for i in SAMPLE
    ]
    checked: list[str] = []
    started: list[tuple[str, str]] = []

    async def check_handoff(repo: str, identifier: str, handoff: str | None) -> None:
        checked.append(identifier)

    async def approve(api_key: str, workflow: Workflow, task: Issue) -> str:
        at = next(i for i, t in enumerate(issues) if t.identifier == task.identifier)
        issues[at] = replace(
            task, status="In Progress", labels=("stage: verify", "Feature")
        )
        return "verify"

    async def start_job(root, repo: str, task: Issue) -> None:
        started.append((task.identifier, task.stage))

    monkeypatch.setattr(tasks_module, "check_handoff", check_handoff)
    monkeypatch.setattr(tasks_module, "approve", approve)
    monkeypatch.setattr(tasks_module, "start_job", start_job)
    app = make_app(issues=issues)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-304")
        await pilot.press("s")
        assert question(app) == (
            "Approve the build of PRE-304 and start its verification?\n\n"
            "1. Approve: build → verify, with its worktree checked\n"
            "2. Start the verifier"
        )
        await pilot.press("y")
        await wait_for(pilot, lambda: bool(started))
        assert checked == ["PRE-304"]
        assert started == [("PRE-304", "verify")]
        await wait_for(pilot, lambda: notes[-1].startswith("PRE-304:"))
        assert notes[-1] == "PRE-304: approved the build, started the verifier"


async def test_s_on_a_verification_at_the_gate_says_approve_or_send_back(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    app, _ = verify_at_gate(make_app, monkeypatch)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-390")
        await pilot.press("s")
        assert app.question is None
        assert notes[-1] == (
            "The verification of PRE-390 is In Review: approve it with a (Done), "
            "or send it back to build with x"
        )


async def test_approving_a_design_checks_no_worktree(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, checked, approved = build_at_gate(make_app, monkeypatch, None)
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-336")
        await pilot.press("a", "y")
        await wait_for(pilot, lambda: bool(approved))
        assert approved == ["PRE-336"]
        assert checked == []


async def test_the_action_line_shows_the_keys_you_have(make_app) -> None:
    app = make_app('[keys]\napprove = ["<Space>a"]\n')
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        line = app.project_screen.detail.query_one(ActionLine)
        assert str(line.render()) == (
            "<Space>a approve → build   x send back with a note   c discuss in chat"
        )
        await pilot.press("G")
        assert not line.display


async def test_za_on_a_task_folds_its_group(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("j", "z", "a")
        assert selected(board) == "group:needs you"
        assert not any(
            isinstance(row, TaskRow) and row.key == "PRE-371" for row in board.rows
        )
        await pilot.press("z", "a")
        assert "PRE-371" in [row.key for row in board.rows]


async def test_detail_tabs(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        markdown = app.project_screen.detail.query_one(Markdown)
        decide = app.project_screen.detail.query_one(DecideView)
        assert decide.display and not markdown.display
        await pilot.press("L")
        await wait_for(pilot, lambda: markdown.source.startswith("# PRE-336"))
        assert markdown.display and not decide.display
        await pilot.press("L")
        await wait_for(pilot, lambda: "Run each stage" in markdown.source)
        await pilot.press("g", "t")
        await wait_for(pilot, lambda: "Fire and forget" in markdown.source)
        await pilot.press("L")
        await wait_for(
            pilot, lambda: "No agent has run on PRE-336 yet" in markdown.source
        )
        await pilot.press("L")
        await wait_for(pilot, lambda: decide.display)
        assert not markdown.display
        await pilot.press("g", "T")
        await wait_for(
            pilot, lambda: "No agent has run on PRE-336 yet" in markdown.source
        )
        await pilot.press("j")
        await wait_for(
            pilot, lambda: "No agent has run on PRE-371 yet" in markdown.source
        )
        assert app.project_screen.detail.issue.identifier == "PRE-371"


async def test_zoom_and_escape(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("l", "ctrl+w", "o")
        assert app.screen.maximized is app.project_screen.detail
        await pilot.press("escape")
        assert app.screen.maximized is None
        assert app.project_screen.focused_pane() == "detail"
        await pilot.press("escape")
        assert app.project_screen.focused_pane() == "board"
        await pilot.press("escape")
        assert app.project_screen.focused_pane() == "board"


@pytest.mark.parametrize("prefix", [("ctrl+w",), ("space", "w")])
async def test_z_after_a_pane_prefix_toggles_zoom(make_app, prefix) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press(*prefix, "z")
        assert app.screen.maximized is app.project_screen.board
        await pilot.press(*prefix, "z")
        assert app.screen.maximized is None


async def test_f_toggles_zoom(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("f")
        assert app.screen.maximized is app.project_screen.board
        await pilot.press("l")
        assert app.screen.maximized is None
        await pilot.press("f")
        assert app.screen.maximized is app.project_screen.detail
        await pilot.press("f")
        assert app.screen.maximized is None
        assert app.project_screen.focused_pane() == "detail"


async def test_changing_pane_ends_zoom(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("space", "w", "o")
        assert app.screen.maximized is app.project_screen.board
        await pilot.press("tab")
        assert app.screen.maximized is None
        assert app.project_screen.focused_pane() == "detail"


async def test_narrow_window_shows_one_pane(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await loaded(app, pilot)
        await wait_for(pilot, lambda: app.screen.maximized is app.project_screen.board)
        # Focus moves on Textual's next callback, so wait for it rather than assume it.
        await pilot.press("l")
        await wait_for(pilot, lambda: app.screen.maximized is app.project_screen.detail)
        await pilot.press("escape")
        await wait_for(pilot, lambda: app.screen.maximized is app.project_screen.board)
        assert app.project_screen.focused_pane() == "board"
        await pilot.resize_terminal(140, 30)
        await wait_for(pilot, lambda: app.screen.maximized is None)
        await pilot.resize_terminal(90, 30)
        await wait_for(pilot, lambda: app.screen.maximized is app.project_screen.board)


async def test_agent_state_reorders_and_keeps_the_cursor(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("j", "j", "j", "j", "j")
        assert selected(board) == "PRE-364"
        app.project_screen.store.set_jobs({"PRE-364": job("PRE-364", "running")})
        assert selected(board) == "PRE-364"
        assert [row.key for row in board.rows][3:6] == [
            "gap:running",
            "group:running",
            "PRE-364",
        ]
        assert "1 running" in status_line(app)
        assert app.project_screen.detail.card().verdict == "Designer running"
        app.project_screen.store.set_jobs({})
        assert "0 running" in status_line(app)


async def test_refresh_keeps_the_selected_task(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("right_curly_bracket", "j")
        assert selected(board) == "PRE-304"
        await pilot.press("R")
        await pilot.pause()
        assert selected(board) == "PRE-304"


async def test_status_line_counts_what_needs_you(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        assert app.project_screen.board.border_title == "buildbananas"
        assert "● 2 need you" in status_line(app)
        app.project_screen.store.set_jobs(
            {"PRE-364": job("PRE-364", "stalled"), "PRE-391": job("PRE-391", "running")}
        )
        assert "● 3 need you" in status_line(app)
        assert "◐ 1 running" in status_line(app)


async def test_empty_project(make_app) -> None:
    app = make_app(issues=[])
    async with app.run_test(size=(120, 30)) as pilot:
        markdown = app.project_screen.detail.query_one(Markdown)
        await wait_for(pilot, lambda: "No issues" in markdown.source)
        assert app.project_screen.highlighted_issue() is None
        assert app.project_screen.board.rows == []


async def test_load_failure_is_shown_in_the_detail(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app()

    async def fetch_issues(api_key: str, project: str, team: str | None) -> list[Issue]:
        raise LinearError("Could not reach Linear: offline")

    monkeypatch.setattr(tasks_module, "fetch_issues", fetch_issues)
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        markdown = app.project_screen.detail.query_one(Markdown)
        await wait_for(pilot, lambda: "offline" in markdown.source)
        assert notes == ["Could not reach Linear: offline"]


async def test_ctrl_bracket_closes_the_help_and_the_question(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("question_mark")
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("ctrl+left_square_bracket")
        assert not isinstance(app.screen, HelpScreen)
        notes = capture_notes(app)
        await pilot.press("a")
        assert app.question is not None
        await pilot.press("ctrl+left_square_bracket")
        assert app.question is None
        assert notes == [CANCELLED]


async def test_a_click_on_a_widget_that_just_went_away_is_ignored(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    # https://github.com/Textualize/textual/issues/6643: the screen map keeps a
    # removed widget until the next redraw, and a click on it used to crash.
    # A redraw can come any time, so the map is made to answer with one.
    app = make_app()
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        gone = Static("gone")
        assert not gone.is_attached
        screen = app.screen
        monkeypatch.setattr(screen, "get_widget_and_offset_at", lambda *_: (gone, None))
        monkeypatch.setattr(screen, "get_widget_at", lambda *_: (gone, None))
        down = events.MouseDown(
            None, 5, 5, 0, 0, 1, False, False, False, screen_x=5, screen_y=5
        )
        await app.on_event(down)
        await pilot.pause()
        assert app.is_running


def chip(app: BuildBananasApp) -> str:
    return app.project_screen.query_one(StatusLine).left().plain


def board_keys(board: Board) -> list[str]:
    return [row.key for row in board.rows]


async def test_search_filters_as_you_type_and_enter_keeps_it(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("ctrl+w", "l", "slash")
        command_line = app.project_screen.query_one(CommandLine)
        assert command_line.is_open
        assert str(command_line.query_one(Static).render()) == "/"
        assert status_line(app).startswith("SEARCH")
        await pilot.press(*"tui")
        await wait_for(pilot, lambda: app.project_screen.store.filter == Filter("tui"))
        assert board_keys(board) == [
            "group:needs you",
            "PRE-336",
            "PRE-371",
            "gap:todo",
            "group:todo",
            "PRE-304",
        ]
        await pilot.press(*" in review")
        await wait_for(pilot, lambda: len(board.rows) == 3)
        await pilot.press("enter")
        assert not command_line.is_open
        assert app.project_screen.focused_pane() == "board"
        assert status_line(app).startswith("NORMAL")
        assert app.project_screen.store.filter == Filter("tui in review")
        assert "/tui in review · 2/8" in chip(app)


async def test_escape_while_searching_puts_back_the_filter_before(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("slash", *"tui", "enter", "slash")
        assert app.project_screen.query_one(CommandLine).query_one(Input).value == "tui"
        await pilot.press("backspace", "backspace", "backspace", *"verify")
        await wait_for(
            pilot, lambda: app.project_screen.store.filter == Filter("verify")
        )
        await pilot.press("escape")
        assert app.project_screen.store.filter == Filter("tui")
        assert not app.project_screen.query_one(CommandLine).is_open
        assert app.project_screen.focused_pane() == "board"


async def test_escape_on_the_board_clears_the_search_then_the_stage(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("space", "f", "d", "slash", *"tui", "enter", "ctrl+w", "l")
        await pilot.press("escape")
        assert app.project_screen.focused_pane() == "board"
        assert app.project_screen.store.filter == Filter("tui", "design")
        await pilot.press("escape")
        assert app.project_screen.store.filter == Filter(stage="design")
        await pilot.press("escape")
        assert app.project_screen.store.filter == Filter()
        assert "/" not in chip(app)
        assert len(board.rows) == 11


async def test_space_f_shows_one_stage(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("space", "f", "v")
        assert board_keys(board) == ["group:todo", "PRE-390"]
        assert "stage: verify · 1/8" in chip(app)
        await pilot.press("space", "f", "b")
        assert board_keys(board) == ["group:todo", "PRE-304", "gap:done", "done"]
        await pilot.press("space", "f", "a")
        assert app.project_screen.store.filter == Filter()
        assert len(board.rows) == 11


async def test_the_cursor_stays_on_a_match_or_moves_to_the_first(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("j")
        assert selected(board) == "PRE-371"
        await pilot.press("slash", *"tui", "enter")
        assert selected(board) == "PRE-371"
        await pilot.press("slash", "backspace", "backspace", "backspace")
        await pilot.press(*"setup", "enter")
        assert selected(board) == "PRE-304"
        assert app.project_screen.store.selected == "PRE-304"
        await pilot.press("slash", *"zzz", "enter")
        assert board.rows == []
        assert app.project_screen.store.selected is None
        assert "No tasks match the filter" in app.project_screen.detail.content()


async def test_filter_command_sets_and_clears_the_search(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("colon", *"filter webhooks", "enter")
        assert app.project_screen.store.filter == Filter("webhooks")
        assert selected(app.project_screen.board) == "PRE-391"
        await pilot.press("colon", *"filter", "enter")
        assert app.project_screen.store.filter == Filter()


async def test_ctrl_n_and_ctrl_p_move_between_matches_while_typing(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("slash", *"tui")
        await wait_for(pilot, lambda: app.project_screen.store.filter == Filter("tui"))
        assert selected(board) == "PRE-336"
        await pilot.press("ctrl+n", "ctrl+n")
        assert selected(board) == "PRE-304"
        assert app.project_screen.store.selected == "PRE-304"
        await pilot.press("ctrl+n")
        assert selected(board) == "PRE-304"
        await pilot.press("ctrl+p")
        assert selected(board) == "PRE-371"
        field = app.project_screen.query_one(CommandLine).query_one(Input)
        assert field.value == "tui"
        assert status_line(app).startswith("SEARCH")
        await pilot.press(*" per")
        await wait_for(
            pilot, lambda: app.project_screen.store.filter == Filter("tui per")
        )
        assert selected(board) == "PRE-371"
        await pilot.press("enter")
        assert selected(board) == "PRE-371"
        assert app.project_screen.focused_pane() == "board"


async def test_one_toast_at_a_time_and_a_problem_waits_for_a_key(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(toast_module, "DONE_SECONDS", 0.05)
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        toasts = app.project_screen.query_one(ToastBar)
        app.notify("first")
        app.notify("second")
        assert (toasts.display, toasts.message) == (True, "second")
        await wait_for(pilot, lambda: not toasts.display)
        app.notify("boom", severity="error")
        await pilot.pause(0.1)
        assert toasts.sticky
        await pilot.press("j")
        assert not toasts.display
        await pilot.press("j", "j", "j", "x")
        assert toasts.sticky and "is not waiting at a gate" in toasts.message


async def test_a_job_that_ends_says_how_to_open_it(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        done = job("PRE-304", "done", "build")
        done.state.cost_usd = 1.5
        app.project_screen.notify_ended(done)
        assert notes[-1] == "PRE-304 build ready ($1.50) · n to open"
        app.project_screen.notify_ended(replace(job("PRE-364", "failed"), error="died"))
        assert notes[-1] == "The designer on PRE-364 died · n to open"
        app.project_screen.notify_ended(
            replace(job("PRE-364", "failed"), error="cancelled")
        )
        assert notes[-1] == "The designer on PRE-364 stopped: cancelled"


def section_marks(app: BuildBananasApp) -> list[str]:
    """Each section as its fold mark and name, with > on the cursor."""
    return [
        f"{'>' if row.has_class('-cursor') else ' '}{'▾' if row.open else '▸'} "
        f"{row.section.name}"
        for row in app.project_screen.detail.decide.rows
    ]


async def open_design(app: BuildBananasApp, pilot) -> None:
    await pilot.press("j", "l")
    await wait_for(pilot, lambda: len(app.project_screen.detail.decide.rows) == 4)
    await pilot.pause()


async def test_j_and_k_move_between_sections_in_the_workspace(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await open_design(app, pilot)
        assert section_marks(app) == [
            ">▸ Approach",
            " ▸ Files to change",
            " ▸ Risks",
            " ▾ Open questions",
        ]
        await pilot.press("2", "j")
        assert app.project_screen.detail.decide.cursor == 2
        await pilot.press("L", "H")
        await pilot.pause()
        assert section_marks(app)[2] == ">▸ Risks"
        await pilot.press("G")
        assert app.project_screen.detail.decide.cursor == 3
        await pilot.press("g", "g", "k")
        assert app.project_screen.detail.decide.cursor == 0
        assert app.project_screen.detail.body.scroll_y == 0


async def test_za_and_enter_fold_the_section_under_the_cursor(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await open_design(app, pilot)
        approach = app.project_screen.detail.decide.rows[0]
        height = approach.size.height
        await pilot.press("z", "a")
        assert approach.open
        await pilot.pause()
        assert approach.size.height > height
        await pilot.press("enter")
        assert not approach.open
        await pilot.press("j", "j", "enter")
        assert notes[-1] == "Risks shows in full already"
        await pilot.press("z", "M")
        assert section_marks(app)[3] == " ▸ Open questions"
        await pilot.press("z", "R")
        assert [mark[1] for mark in section_marks(app)] == ["▾", "▾", "▸", "▾"]
        # What you unfolded stays so for the task when you come back to it.
        await pilot.press("h", "k", "j", "l")
        await wait_for(pilot, lambda: app.project_screen.detail.decide.key == "PRE-371")
        assert [mark[1] for mark in section_marks(app)] == ["▾", "▾", "▸", "▾"]
        assert app.project_screen.detail.decide.cursor == 0


async def test_folds_say_why_when_there_is_nothing_to_fold(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("l", "L", "z", "a")
        assert app.project_screen.detail.tab == TASK
        assert notes[-1] == "Nothing to fold on the Task tab: sections fold on Decide"
        await pilot.press("H", "h")
        while selected(board) != "PRE-364":
            await pilot.press("j")
        await pilot.press("l", "z", "R")
        assert app.project_screen.detail.tab == DECIDE
        assert notes[-1] == "Nothing to fold: this view has no sections"


async def test_zr_and_zm_unfold_and_fold_every_group(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        board = await loaded(app, pilot)
        await pilot.press("j", "z", "M")
        assert selected(board) == "group:needs you"
        assert not any(isinstance(row, TaskRow) for row in board.rows)
        await pilot.press("z", "R")
        assert selected(board) == "group:needs you"
        assert {"PRE-371", "PRE-337"} <= {row.key for row in board.rows}


async def test_gl_opens_the_log_tab_from_anywhere(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        markdown = app.project_screen.detail.query_one(Markdown)
        await pilot.press("g", "l")
        assert (app.project_screen.detail.tab, app.project_screen.focused_pane()) == (
            LOG,
            "detail",
        )
        await wait_for(
            pilot, lambda: "No agent has run on PRE-336 yet" in markdown.source
        )


@pytest.mark.parametrize(
    ("pane", "keys", "note"),
    [
        ("detail", ("left_curly_bracket",), "{ works in the task list"),
        ("board", ("i",), "i does nothing: ? lists every key"),
        ("board", ("Q",), "Q does nothing: ? lists every key"),
        ("detail", ("g", "q"), "gq does nothing: ? lists every key"),
        ("board", ("ctrl+w", "x"), "<C-w>x does nothing: ? lists every key"),
        ("board", ("ctrl+s",), None),
        ("board", ("pagedown", "left"), None),
    ],
)
async def test_a_key_that_does_nothing_here_says_why(
    make_app, pane: str, keys: tuple[str, ...], note: str | None
) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        app.project_screen.focus_pane(pane)
        await pilot.press(*keys)
        assert notes == ([note] if note else [])
        assert app.keys.pending == ""


async def test_the_warning_shows_as_a_toast(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        toasts = app.project_screen.query_one(ToastBar)
        await pilot.press("Q")
        assert toasts.sticky
        assert toasts.message == "Q does nothing: ? lists every key"


@pytest.mark.parametrize(
    ("pane", "prefix", "shown"),
    [
        ("board", ("g",), ["gg  top", "gl  log tab", "gt  next tab"]),
        ("detail", ("z",), ["zM  fold all", "zR  unfold all", "za  fold or unfold"]),
        ("board", ("space",), ["<Space>f  +more", "<Space>w  +more"]),
        ("board", ("space", "w"), ["<Space>wh  task list", "<Space>wo  zoom pane"]),
        ("detail", ("ctrl+w",), ["<C-w>h  task list", "<C-w>l  workspace"]),
        (
            "board",
            ("y",),
            ["yb  copy the build branch", "yi  copy the task ID", "yu  copy the"],
        ),
        ("detail", ("g",), ["gx  open in Linear"]),
    ],
)
async def test_which_key_for_every_prefix(
    make_app, pane: str, prefix: tuple[str, ...], shown: list[str]
) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        app.project_screen.focus_pane(pane)
        app.notify("done")
        which_key = app.project_screen.query_one(WhichKey)
        await pilot.press(*prefix)
        await wait_for(pilot, lambda: which_key.display)
        lines = str(which_key.render()).splitlines()
        for line in shown:
            assert any(text.startswith(line) for text in lines), line
        assert not app.project_screen.query_one(ToastBar).display


@pytest.mark.parametrize(
    ("line", "check"),
    [
        ("log", lambda app: app.project_screen.detail.tab == LOG),
        ("tasks", lambda app: app.project_screen.focused_pane() == "board"),
        ("workspace", lambda app: app.project_screen.focused_pane() == "detail"),
        ("next", lambda app: app.project_screen.store.selected == "PRE-371"),
        ("tabnext", lambda app: app.project_screen.detail.tab == TASK),
        ("fold-all", lambda app: app.project_screen.board.folded),
        ("stage-build", lambda app: app.project_screen.store.filter.stage == "build"),
        ("copy-id", lambda app: app.clipboard == "PRE-336"),
    ],
)
async def test_actions_run_from_the_command_line(make_app, line: str, check) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press(":", *line, "enter")
        await pilot.pause()
        assert check(app)


async def test_y_copies_the_task_and_its_build(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press(":", *"filter setup", "enter")
        assert app.project_screen.store.selected == "PRE-304"
        await pilot.press("y", "i")
        assert app.clipboard == "PRE-304"
        assert notes[-1] == "Copied the ID of PRE-304"
        await pilot.press("y", "u")
        assert app.clipboard == "https://linear.app/x/PRE-304"
        await pilot.press("y", "b")
        assert app.clipboard == "bb/PRE-304"
        assert notes[-1] == "Copied the branch of PRE-304"
        app.project_screen.focus_pane("detail")
        await pilot.press("y", "c")
        assert app.clipboard == (
            "git commit -m 'feat(setup): add a first-run project setup screen'"
        )
        assert notes[-1] == "Copied the commit commands of PRE-304"


async def test_y_on_a_task_without_a_build_warns(make_app) -> None:
    app = make_app()
    notes = capture_notes(app)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        assert app.project_screen.store.selected == "PRE-336"
        await pilot.press("y", "b")
        assert notes[-1] == "PRE-336 has no build yet"
        assert app.clipboard == ""


async def test_y_loads_the_comments_it_does_not_have(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press(":", *"filter setup", "enter")
        del app.project_screen.store.comments["PRE-304"]
        await pilot.press("y", "b")
        await wait_for(pilot, lambda: app.clipboard == "bb/PRE-304")


async def test_gx_opens_the_task_in_linear(make_app) -> None:
    app = make_app()
    opened: list[str] = []
    app.open_url = lambda url, **_: opened.append(url)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("g", "x")
        assert opened == ["https://linear.app/x/PRE-336"]


def job_on_336_at(monkeypatch: pytest.MonkeyPatch, stage: str, linear_stage: str):
    """PRE-336 is cached at design; its job runs `stage`; Linear has `linear_stage`."""
    stopped: list[str] = []

    async def cancel_job(root, identifier: str, reason: str = "cancelled") -> None:
        stopped.append(reason)

    async def read_jobs(root, stall_minutes: int) -> dict:
        return {"PRE-336": job("PRE-336", "running", stage)}

    async def fetch_issue(api_key: str, identifier: str) -> Issue:
        cached = next(i for i in SAMPLE if i.identifier == identifier)
        return replace(cached, labels=(f"stage: {linear_stage}", "Feature"))

    monkeypatch.setattr(tasks_module, "cancel_job", cancel_job)
    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    monkeypatch.setattr(tasks_module, "fetch_issue", fetch_issue)
    return stopped


async def test_a_job_on_a_task_changed_outside_the_tui_keeps_running(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = job_on_336_at(monkeypatch, "build", linear_stage="build")
    issues = list(SAMPLE)
    app = make_app(issues=issues)
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        issues[0] = replace(issues[0], labels=("stage: build", "Feature"))
        await wait_for(pilot, lambda: "PRE-336" in app.project_screen.store.busy)
        await wait_for(
            pilot, lambda: app.project_screen.store.issues["PRE-336"].stage == "build"
        )
        await served(app).tasks.load_jobs()
        assert stopped == []


async def test_a_job_linear_moved_past_is_stopped(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = job_on_336_at(monkeypatch, "build", linear_stage="design")
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await wait_for(pilot, lambda: bool(stopped))
        assert stopped == ["superseded: stage is now design"]


def append_events(root: Path, identifier: str, *events: dict) -> None:
    folder = job_files.job_folder(state_root(root), identifier)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / job_files.EVENTS_FILE, "a", encoding="utf-8") as file:
        file.writelines(json.dumps(event) + "\n" for event in events)


def said(text: str) -> dict:
    return {
        "type": "assistant",
        "parent_tool_use_id": None,
        "content": [{"type": "text", "text": text}],
    }


async def test_the_log_tab_follows_the_selected_task_job(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    jobs = {"PRE-336": job("PRE-336", "running")}

    async def read_jobs(root, stall_minutes: int) -> dict:
        return dict(jobs)

    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    app = make_app()
    append_events(tmp_path, "PRE-336", {"type": "stage", "stage": "design"})
    append_events(tmp_path, "PRE-336", said("Reading the repo."))
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-336")
        await pilot.press("g", "l")
        await wait_for(
            pilot, lambda: "Reading the repo." in app.project_screen.detail.content()
        )
        assert app.project_screen.detail.content() == (
            "# Designer\n\nReading the repo.\n\n_The designer is working…_"
        )
        append_events(tmp_path, "PRE-336", said("Writing the design."))
        await served(app).tasks.load_jobs()
        await wait_for(
            pilot, lambda: "Writing the design." in app.project_screen.detail.content()
        )
        assert app.project_screen.detail.content().count("Reading the repo.") == 1
        jobs["PRE-336"] = job("PRE-336", "done")
        await served(app).tasks.load_jobs()
        await wait_for(pilot, lambda: "finished" in app.project_screen.detail.content())
        assert app.project_screen.detail.content().endswith(
            "**The designer finished and posted its handoff**"
        )


async def test_a_new_job_starts_the_log_over(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    jobs = {"PRE-336": job("PRE-336", "failed")}

    async def read_jobs(root, stall_minutes: int) -> dict:
        return dict(jobs)

    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    app = make_app()
    append_events(tmp_path, "PRE-336", said("First run."))
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("g", "l")
        await wait_for(
            pilot, lambda: "First run." in app.project_screen.detail.content()
        )
        folder = job_files.job_folder(served(app).tasks.jobs_root, "PRE-336")
        (folder / job_files.EVENTS_FILE).write_text("")
        append_events(tmp_path, "PRE-336", said("Second run."))
        jobs["PRE-336"] = job("PRE-336", "running")
        jobs["PRE-336"].state.started_at = 5.0
        await served(app).tasks.load_jobs()
        await wait_for(
            pilot, lambda: "Second run." in app.project_screen.detail.content()
        )
        assert "First run." not in app.project_screen.detail.content()


async def test_the_log_tab_without_a_job(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await loaded(app, pilot)
        await pilot.press("g", "l")
        assert (
            app.project_screen.detail.content() == "_No agent has run on PRE-336 yet._"
        )


async def test_the_log_opens_at_the_end_and_follows_only_from_there(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def read_jobs(root, stall_minutes: int) -> dict:
        return {"PRE-336": job("PRE-336", "running")}

    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    app = make_app()
    append_events(tmp_path, "PRE-336", *(said(f"Step {n}.") for n in range(40)))
    async with app.run_test(size=(120, 30)) as pilot:
        await select_task(pilot, await loaded(app, pilot), "PRE-336")
        body = app.project_screen.detail.body
        markdown = app.project_screen.detail.query_one(Markdown)

        async def rendered(text: str) -> None:
            # Shown, laid out, and every scroll it asked for done.
            await wait_for(pilot, lambda: text in markdown.source)
            await pilot.pause()
            await pilot.pause()

        await pilot.press("g", "l")
        await rendered("Step 39.")
        assert body.max_scroll_y > 0
        assert body.scroll_y == body.max_scroll_y
        append_events(tmp_path, "PRE-336", said("Step 40."))
        await served(app).tasks.load_jobs()
        await rendered("Step 40.")
        assert body.scroll_y == body.max_scroll_y
        body.scroll_to(y=3, animate=False, immediate=True)
        append_events(tmp_path, "PRE-336", said("Step 41."))
        await served(app).tasks.load_jobs()
        await rendered("Step 41.")
        assert body.scroll_y == 3
