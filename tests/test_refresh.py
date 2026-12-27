import asyncio
import time
from pathlib import Path

import pytest
from conftest import DISCUSSION, SAMPLE, issue, wait_for
from textual.widgets import Markdown

from buildbananas.core.models import Comment, Issue
from buildbananas.services import tasks as tasks_module
from buildbananas.services.linear import LinearError
from buildbananas.state.cache import Cache
from buildbananas.state.files import project_folder
from buildbananas.ui.app import BuildBananasApp
from buildbananas.ui.widgets.detail import Detail
from buildbananas.ui.widgets.status_line import StatusLine

PROJECT = "Agent Workflow Harness"
MANY = [
    issue(n, f"Task {n}", "design", description="line\n\n" * 80) for n in range(1, 41)
]
OLD_HANDOFF = Comment("bot", "**[designer]**\n\nOld design.", "2026-11-30T10:00:00Z")


def cache_for(tmp_path: Path) -> Cache:
    return Cache(project_folder(tmp_path / "cache", PROJECT, str(tmp_path / "repo")))


def serve(monkeypatch: pytest.MonkeyPatch, issues: list[Issue]) -> None:
    async def fetch_issues(api_key: str, project: str, team: str | None) -> list[Issue]:
        return list(issues)

    monkeypatch.setattr(tasks_module, "fetch_issues", fetch_issues)


def status_line(app: BuildBananasApp) -> str:
    return str(app.project_screen.query_one(StatusLine).render())


def count_renders(app: BuildBananasApp) -> list[str]:
    sources: list[str] = []
    detail = app.project_screen.query_one(Detail)
    write = detail.write

    async def counted(source: str) -> None:
        sources.append(source)
        await write(source)

    detail.write = counted
    return sources


async def idle(app: BuildBananasApp, pilot) -> None:
    await wait_for(pilot, lambda: not any(w.is_running for w in app.workers))


async def settled(app: BuildBananasApp, pilot) -> None:
    await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
    await wait_for(pilot, lambda: not app.project_screen.detail.loading)
    await idle(app, pilot)
    await pilot.pause()


async def test_refresh_keeps_the_cursor_on_its_screen_line(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(issues=MANY)
    async with app.run_test(size=(120, 20)) as pilot:
        board = app.project_screen.board
        await settled(app, pilot)
        await pilot.press("3", "0", "G")
        await wait_for(pilot, lambda: board.scroll_y > 0)
        line = board.cursor - board.scroll_y
        serve(
            monkeypatch,
            [issue(99, "New review", "design", "In Review", "started"), *MANY],
        )
        await pilot.press("R")
        await wait_for(pilot, lambda: "PRE-99" in app.project_screen.store.issues)
        await pilot.pause()
        assert board.row.key == "PRE-29"
        assert board.cursor - board.scroll_y == line


async def test_identical_refresh_redraws_nothing(make_app) -> None:
    app = make_app(issues=MANY)
    async with app.run_test(size=(120, 30)) as pilot:
        await settled(app, pilot)
        await pilot.press("L", "l", "1", "0", "j")
        body = app.project_screen.detail.body
        assert body.scroll_y == 10
        renders = count_renders(app)
        await pilot.press("R")
        await idle(app, pilot)
        await pilot.pause()
        assert renders == []
        assert body.scroll_y == 10


async def test_refresh_updates_the_task_in_place(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(issues=MANY)
    async with app.run_test(size=(120, 30)) as pilot:
        await settled(app, pilot)
        await pilot.press("L", "l", "1", "0", "j")
        edited = issue(1, "Task 1 renamed", "design", description="line\n\n" * 80)
        serve(monkeypatch, [edited, *MANY[1:]])
        await pilot.press("R")
        markdown = app.project_screen.detail.query_one(Markdown)
        await wait_for(pilot, lambda: "Task 1 renamed" in markdown.source)
        await idle(app, pilot)
        await pilot.pause()
        assert app.project_screen.detail.body.scroll_y == 10
        assert app.project_screen.focused_pane() == "detail"


async def test_refresh_keeps_the_comments_tab_without_reloading(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await settled(app, pilot)
        await pilot.press("L", "L", "L")
        markdown = app.project_screen.detail.query_one(Markdown)
        await wait_for(pilot, lambda: "Fire and forget" in markdown.source)
        renders = count_renders(app)
        await pilot.press("R")
        await idle(app, pilot)
        await pilot.pause()
        assert renders == []
        assert "Fire and forget" in markdown.source


async def test_cached_issues_show_while_linear_is_slow(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_for(tmp_path).save_issues(SAMPLE[:3], time.time() - 60)
    app = make_app()
    release = asyncio.Event()

    async def slow_fetch(api_key: str, project: str, team: str | None) -> list[Issue]:
        await release.wait()
        return list(SAMPLE)

    monkeypatch.setattr(tasks_module, "fetch_issues", slow_fetch)
    async with app.run_test(size=(120, 30)) as pilot:
        await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
        assert len(app.project_screen.store.issues) == 3
        assert "cached" in status_line(app) and "refreshing" in status_line(app)
        release.set()
        await wait_for(
            pilot, lambda: len(app.project_screen.store.issues) == len(SAMPLE)
        )
        await pilot.pause()
        assert "cached" not in status_line(app) and "refreshing" not in status_line(app)
        assert app.project_screen.board.row.key == "PRE-336"
    assert cache_for(tmp_path).load_issues()[0] == SAMPLE


async def test_cached_comments_show_then_fresh_ones(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = cache_for(tmp_path)
    cache.save_issues(SAMPLE, time.time())
    cache.save_comments("PRE-336", [OLD_HANDOFF])
    app = make_app()
    release = asyncio.Event()

    async def slow_comments(api_key: str, issue: Issue) -> list[Comment]:
        await release.wait()
        return list(DISCUSSION.get(issue.identifier, []))

    monkeypatch.setattr(tasks_module, "fetch_comments", slow_comments)
    async with app.run_test(size=(120, 30)) as pilot:
        markdown = app.project_screen.detail.query_one(Markdown)
        await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
        await pilot.press("L", "L")
        await wait_for(pilot, lambda: "Old design" in markdown.source)
        release.set()
        await wait_for(pilot, lambda: "Run each stage" in markdown.source)
    assert cache.load_comments("PRE-336") == DISCUSSION["PRE-336"]


async def test_failed_refresh_keeps_cached_tasks(
    make_app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_for(tmp_path).save_issues(SAMPLE, time.time())
    app = make_app()

    async def offline(api_key: str, project: str, team: str | None) -> list[Issue]:
        raise LinearError("Could not reach Linear: offline")

    monkeypatch.setattr(tasks_module, "fetch_issues", offline)
    async with app.run_test(size=(120, 30)) as pilot:
        await wait_for(pilot, lambda: "offline" in status_line(app))
        assert "cached" in status_line(app)
        assert app.project_screen.board.row.key == "PRE-336"


async def test_comment_refresh_failure_keeps_cached_comments(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await settled(app, pilot)
        notes: list[str] = []
        app.notify = lambda message, **_: notes.append(message)

        async def offline(api_key: str, issue: Issue) -> list[Comment]:
            raise LinearError("offline")

        monkeypatch.setattr(tasks_module, "fetch_comments", offline)
        await pilot.press("R")
        await wait_for(pilot, lambda: bool(notes))
        assert notes == ["PRE-336: could not refresh comments: offline"]
        assert app.project_screen.store.comments["PRE-336"] == tuple(
            DISCUSSION["PRE-336"]
        )
        assert not app.project_screen.detail.loading
