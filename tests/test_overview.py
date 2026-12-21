"""The list of every project: what it shows, and going between it and a project."""

import pytest
from bananad_harness import InProcess, served
from conftest import job, wait_for
from test_app_keys import question

from buildbananas.bananad import server as server_module
from buildbananas.core.workflow import ConfigError
from buildbananas.ui.app import BuildBananasApp
from buildbananas.ui.overview_screen import OverviewScreen
from buildbananas.ui.project_screen import ProjectScreen
from buildbananas.ui.widgets.project_list import EMPTY, ProjectList
from buildbananas.ui.widgets.toast import ToastBar


def project_list(app: BuildBananasApp) -> ProjectList:
    return app.overview.query_one(ProjectList)


def toast(screen) -> str:
    bar = screen.query_one(ToastBar)
    return bar.message if bar.display else ""


async def on_board(app: BuildBananasApp, pilot) -> None:
    await wait_for(
        pilot,
        lambda: (
            isinstance(app.screen, ProjectScreen) and app.screen.board.issue is not None
        ),
    )


async def listed(app: BuildBananasApp, pilot) -> ProjectList:
    projects = project_list(app)
    await wait_for(
        pilot,
        lambda: isinstance(app.screen, OverviewScreen) and bool(projects.entries),
    )
    return projects


async def test_outside_a_repo_it_starts_on_the_list_of_projects(make_app) -> None:
    app = make_app(start=False)
    async with app.run_test(size=(120, 30)) as pilot:
        projects = project_list(app)
        await wait_for(pilot, lambda: projects.loaded)
        assert app.screen is app.overview
        assert app.project_screen is None
        assert projects.render_line(0).text.strip() == EMPTY


async def test_P_shows_every_project_with_what_needs_you(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await on_board(app, pilot)
        counts = served(app).service.store.counts
        await pilot.press("P")
        projects = await listed(app, pilot)
        [entry] = projects.entries
        assert (entry.name, entry.counts, entry.error) == ("repo", counts, None)
        assert app.focused is projects

        # Counts follow bananad live.
        daemon = app.session.client
        assert isinstance(daemon, InProcess)
        store = daemon.daemon.projects[entry.path].service.store
        idle = next(
            i
            for i in store.issues.values()
            if not i.closed and i.identifier not in store.jobs
        )
        store.set_jobs({**store.jobs, idle.identifier: job(idle.identifier, "running")})
        assert store.counts.running == counts.running + 1
        await wait_for(pilot, lambda: projects.entries[0].counts == store.counts)


async def test_a_project_opens_again_where_it_was_left(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await on_board(app, pilot)
        first = app.screen
        await pilot.press("j")
        selected = first.store.selected
        assert selected == "PRE-371"
        await pilot.press("P")
        await listed(app, pilot)
        await pilot.press("enter")
        await on_board(app, pilot)
        assert app.screen is not first
        assert app.screen.board.border_title == "repo"
        await wait_for(pilot, lambda: app.screen.store.selected == selected)


async def test_x_forgets_a_project_once_you_say_yes(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await on_board(app, pilot)
        await pilot.press("P")
        projects = await listed(app, pilot)
        path = projects.entries[0].path
        await pilot.press("x")
        assert question(app).startswith(f"Forget {path}?")
        await pilot.press("n")
        assert projects.entries
        await pilot.press("x", "y")
        await wait_for(pilot, lambda: not projects.entries)
        await wait_for(pilot, lambda: toast(app.overview) == "Forgot repo")
        assert projects.render_line(0).text.strip() == EMPTY


async def test_keys_of_a_project_do_nothing_in_the_list(make_app) -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await on_board(app, pilot)
        await pilot.press("P")
        await listed(app, pilot)
        await pilot.press("a")
        assert toast(app.overview) == "a does nothing: ? lists every key"
        await pilot.press("escape", "P")
        assert app.screen is app.overview


async def test_a_project_that_cannot_open_goes_back_saying_why(
    monkeypatch: pytest.MonkeyPatch, make_app
) -> None:
    def read_workflow(repo: str) -> None:
        raise ConfigError("Bad .buildbananas/config.toml")

    monkeypatch.setattr(server_module, "read_workflow", read_workflow)
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        await wait_for(pilot, lambda: app.screen is app.overview)
        await wait_for(
            pilot, lambda: toast(app.overview) == "Bad .buildbananas/config.toml"
        )
        assert app.return_code is None
