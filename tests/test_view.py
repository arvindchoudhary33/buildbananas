import asyncio
import json
from pathlib import Path

import pytest
from conftest import issue, wait_for
from textual.widgets import Markdown

from buildbananas.core.models import Comment, Issue
from buildbananas.services import tasks as tasks_module
from buildbananas.state.files import project_folder
from buildbananas.state.store import Filter
from buildbananas.state.view import VERSION, View, load_view, save_view
from buildbananas.ui.widgets.detail import HANDOFF

PROJECT = "Agent Workflow Harness"
MANY = [issue(n, f"Task {n}", "design") for n in range(1, 41)]
LONG_HANDOFF = Comment(
    "bot",
    "**[designer]**\n\n" + "\n\n".join(f"Step {n}" for n in range(1, 80)),
    "2026-12-01T10:00:00Z",
)


def view_folder(tmp_path: Path) -> Path:
    return project_folder(tmp_path / "state", PROJECT, str(tmp_path / "repo"))


def serve_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
        return [LONG_HANDOFF] if issue.identifier == "PRE-25" else []

    monkeypatch.setattr(tasks_module, "fetch_comments", fetch_comments)


def test_view_round_trip(tmp_path: Path) -> None:
    folder = view_folder(tmp_path)
    assert load_view(folder) is None
    view = View("PRE-3", 4, ("build",), ("design",), 2, 17, "detail", "build")
    save_view(folder, view)
    assert load_view(folder) == view
    assert folder.stat().st_mode & 0o777 == 0o700


def test_a_view_saved_before_stage_filters_still_loads(tmp_path: Path) -> None:
    folder = view_folder(tmp_path)
    save_view(folder, View("PRE-3", 4, (), (), 0, 0, "board"))
    data = json.loads((folder / "view.json").read_text())
    del data["stage_filter"]
    (folder / "view.json").write_text(json.dumps(data))
    assert load_view(folder) == View("PRE-3", 4, (), (), 0, 0, "board")


async def test_the_stage_filter_survives_a_restart_but_the_search_does_not(
    make_app,
) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
        await pilot.press("space", "f", "b", "slash", *"setup", "enter", "q", "y")

    again = make_app()
    async with again.run_test(size=(120, 30)) as pilot:
        await wait_for(pilot, lambda: again.project_screen.board.issue is not None)
        assert again.project_screen.store.filter == Filter(stage="build")
        assert again.project_screen.board.row.key == "PRE-304"


@pytest.mark.parametrize(
    "data",
    [
        {"version": VERSION + 1},
        {"version": VERSION, "selected": 3},
        {"version": VERSION, "selected": "PRE-1", "board_line": "x"},
    ],
)
def test_bad_view_reads_as_nothing(tmp_path: Path, data: dict) -> None:
    folder = view_folder(tmp_path)
    folder.mkdir(parents=True)
    (folder / "view.json").write_text(json.dumps(data))
    assert load_view(folder) is None


async def test_restart_opens_the_same_view(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(issues=MANY)
    serve_handoff(monkeypatch)
    async with app.run_test(size=(120, 20)) as pilot:
        await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
        await pilot.press("2", "6", "G", "L", "L", "l")
        markdown = app.project_screen.detail.query_one(Markdown)
        await wait_for(pilot, lambda: "Step 79" in markdown.source)
        await pilot.press("1", "5", "j")
        assert app.project_screen.detail.body.scroll_y == 15
        line = app.project_screen.board.cursor - app.project_screen.board.scroll_y
        await pilot.press("q", "y")

    again = make_app(issues=MANY)
    serve_handoff(monkeypatch)
    async with again.run_test(size=(120, 20)) as pilot:
        board, detail = again.project_screen.board, again.project_screen.detail
        await wait_for(pilot, lambda: detail.body.scroll_y == 15)
        assert board.row.key == "PRE-25"
        assert board.cursor - board.scroll_y == line
        assert detail.tab == HANDOFF
        assert again.project_screen.focused_pane() == "detail"


async def test_a_deleted_task_falls_back_to_the_first(make_app, tmp_path: Path) -> None:
    save_view(view_folder(tmp_path), View("PRE-999", 5, (), (), HANDOFF, 30, "board"))
    app = make_app(issues=MANY)
    async with app.run_test(size=(120, 20)) as pilot:
        await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
        assert app.project_screen.board.row.key == "PRE-1"
        assert app.project_screen.detail.restoring is None
        await pilot.pause()
        assert app.project_screen.detail.scroll_position == 0


async def test_a_slow_start_keeps_the_saved_view(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    saved = View("PRE-7", 3, ("build",), (), HANDOFF, 12, "detail")
    save_view(view_folder(tmp_path), saved)
    app = make_app()

    async def never(api_key: str, project: str, team: str | None) -> list[Issue]:
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(tasks_module, "fetch_issues", never)
    async with app.run_test(size=(120, 20)) as pilot:
        await pilot.pause()
        app.project_screen.save_view()
        await pilot.press("q", "y")
    assert load_view(view_folder(tmp_path)) == saved
