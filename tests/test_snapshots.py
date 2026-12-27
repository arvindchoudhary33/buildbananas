"""Screenshots of the layout; update with `uv run pytest --snapshot-update` after checking them."""

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
from bananad_harness import state_root
from conftest import NOW, SAMPLE, job, wait_for
from sdk_fakes import FakeClient, result, text, tool
from textual.widgets import Markdown

from buildbananas.core.jobs import DIED, Activity
from buildbananas.services import chat as chat_module
from buildbananas.services import chat_service as chat_service_module
from buildbananas.services import tasks as tasks_module
from buildbananas.state.cache import Cache
from buildbananas.state.files import project_folder
from buildbananas.state.job_files import EVENTS_FILE, job_folder
from buildbananas.ui.app import BuildBananasApp

WIDE = (120, 30)
NARROW = (80, 24)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch):
    """Ages and sync times read the same clock in every run, in UTC."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    monkeypatch.setattr(time, "time", lambda: NOW)
    yield
    monkeypatch.undo()
    time.tzset()


def settled(app: BuildBananasApp, *keys: str):
    """Press `keys` once the board is loaded, then wait until the detail has drawn."""

    async def run_before(pilot) -> None:
        await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
        await pilot.press(*keys)
        markdown = app.project_screen.detail.query_one(Markdown)
        await wait_for(pilot, lambda: not app.project_screen.detail.loading)
        await wait_for(
            pilot, lambda: markdown.source == app.project_screen.detail.content()
        )
        await pilot.pause()

    return run_before


def test_wide_layout(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app))


def test_every_project(make_app, snap_compare) -> None:
    app = make_app()

    async def run_before(pilot) -> None:
        await wait_for(pilot, lambda: app.project_screen.board.issue is not None)
        await pilot.press("P")
        projects = app.overview.projects
        await wait_for(pilot, lambda: bool(projects.entries))
        await pilot.pause()

    assert snap_compare(app, terminal_size=WIDE, run_before=run_before)


def test_decide_a_second_design_round(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, "j"))


def test_decide_a_build(make_app, snap_compare) -> None:
    issues = [
        replace(i, status="In Review") if i.identifier == "PRE-304" else i
        for i in SAMPLE
    ]
    app = make_app(issues=issues)
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, "n", "n"))


def test_decide_a_running_agent(
    make_app, snap_compare, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = job("PRE-364", "running")
    state = running.state
    state.phase, state.tool_calls, state.cost_usd = "editing", 23, 0.84
    state.running_at, state.last_tool, state.last_output_at = (
        NOW - 252,
        "Edit",
        NOW - 12,
    )
    calls = (
        Activity("Edit", "src/buildbananas/job.py", NOW - 12),
        Activity("Bash", "uvx ruff check .", NOW - 40),
        Activity("Read", "src/buildbananas/services/runner.py", NOW - 70),
        Activity("Grep", "stream-json", NOW - 130),
    )

    async def read_jobs(*_):
        return {"PRE-364": replace(running, activity=calls)}

    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    app = make_app()
    keys = ("right_curly_bracket", "j")
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, *keys))


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_a_question_with_a_note(make_app, snap_compare, size: tuple[int, int]) -> None:
    app = make_app()
    keys = ("x", *"needs a test")
    assert snap_compare(app, terminal_size=size, run_before=settled(app, *keys))


def test_a_yes_or_no_question(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, "a"))


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_a_question_with_steps(
    make_app, snap_compare, tmp_path: Path, size: tuple[int, int]
) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=size, run_before=settled(app, "s"))


def test_a_warning_toast(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(
        app, terminal_size=WIDE, run_before=settled(app, "j", "j", "j", "x")
    )


def test_handoff_tab_in_detail(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, "l", "L", "L"))


def test_folded_group_and_open_done(make_app, snap_compare) -> None:
    app = make_app()
    keys = ("z", "a", "right_curly_bracket", "right_curly_bracket", "enter")
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, *keys))


def test_agents_in_every_group(
    make_app, snap_compare, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = {
        "PRE-364": job("PRE-364", "running"),
        "PRE-390": job("PRE-390", "stalled", "verify"),
        "PRE-391": replace(job("PRE-391", "failed"), error=DIED),
        "PRE-304": job("PRE-304", "queued", "build"),
    }

    async def read_jobs(*_):
        return dict(jobs)

    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app))


def test_filtered_board(make_app, snap_compare) -> None:
    app = make_app()
    keys = ("space", "f", "d", "slash", *"in review", "enter")
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, *keys))


def test_zoomed_board(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, "ctrl+w", "o"))


def test_narrow_window_shows_the_task_list_alone(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=NARROW, run_before=settled(app))


def test_narrow_window_shows_the_detail_alone(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=NARROW, run_before=settled(app, "l"))


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_help_screen(make_app, snap_compare, size: tuple[int, int]) -> None:
    app = make_app()
    app.project_screen.keymap_path = Path.home() / ".config/buildbananas/keymap.toml"
    assert snap_compare(app, terminal_size=size, run_before=settled(app, "?"))


def test_help_search(make_app, snap_compare) -> None:
    app = make_app()
    app.project_screen.keymap_path = Path.home() / ".config/buildbananas/keymap.toml"
    keys = ("?", "slash", *"tab")
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, *keys))


def test_the_action_menu(make_app, snap_compare) -> None:
    app = make_app()
    keys = ("j", "j", "j", "j", "j", "enter")
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, *keys))


def test_cached_tasks_while_refreshing(
    make_app, snap_compare, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache = Cache(
        project_folder(
            tmp_path / "cache", "Agent Workflow Harness", str(tmp_path / "repo")
        )
    )
    cache.save_issues(SAMPLE, NOW - 900)
    app = make_app()

    async def never(api_key: str, project: str, team: str | None):
        await asyncio.Event().wait()

    monkeypatch.setattr(tasks_module, "fetch_issues", never)
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app))


def chat_with_a_reply(app: BuildBananasApp, monkeypatch: pytest.MonkeyPatch):
    clients: list[FakeClient] = []

    def factory(options) -> FakeClient:
        clients.append(FakeClient(options))
        return clients[-1]

    async def open_task_chat(*args):
        return await chat_module.open_task_chat(*args, client_factory=factory)

    monkeypatch.setattr(chat_service_module, "open_task_chat", open_task_chat)
    dock = app.project_screen.chat_dock

    async def run_before(pilot) -> None:
        await settled(app)(pilot)
        await pilot.press("c")
        await wait_for(pilot, lambda: dock.chat.state == "open")
        await pilot.press(*"why", "space", *"two", "space", *"files", "enter")
        # The app sends from a worker; the reply waits until the client has the message.
        await wait_for(pilot, lambda: bool(clients[-1].sent))
        clients[-1].push(
            text(
                "Because the **engine** has no Textual import, so it is tested alone."
            ),
            tool("Read", {"file_path": "src/buildbananas/services/chat.py"}),
            text("Checked: `ChatSession` only emits events."),
            result(0.04),
        )
        await wait_for(pilot, lambda: dock.border_subtitle == "ready · $0.04")
        await pilot.press(*"and", "space", *"the", "space", *"store?")
        # The picture once the whole reply and the typed text are drawn, not after a guess.
        await wait_for(
            pilot,
            lambda: any(
                isinstance(child, Markdown) and "ChatSession" in child.source
                for child in dock.log.children
            ),
        )
        await wait_for(pilot, lambda: dock.input.text == "and the store?")
        await pilot.pause()
        await pilot.pause()

    return run_before


@pytest.mark.parametrize("size", [WIDE, NARROW], ids=["wide", "narrow"])
def test_chat_dock(
    make_app,
    snap_compare,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    app = make_app()
    assert snap_compare(
        app, terminal_size=size, run_before=chat_with_a_reply(app, monkeypatch)
    )


def test_steer_a_running_agent(
    make_app, snap_compare, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def read_jobs(*_):
        return {"PRE-364": job("PRE-364", "running")}

    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    app = make_app()
    folder = job_folder(state_root(tmp_path), "PRE-364")
    folder.mkdir(parents=True)
    steer = "Keep the guard in the runner, not in job.py"
    events = [
        {"type": "assistant", "content": [{"type": "text", "text": "I'll start with how the runner reads usage."}]},
        {"type": "assistant", "content": [{"type": "tool_use", "name": "Read", "input": "src/buildbananas/services/runner.py"}]},
        {"type": "assistant", "content": [{"type": "tool_use", "name": "Grep", "input": "input_tokens"}]},
        {"type": "steer", "id": "2b0e8f0e-6b8a-4d1e-9d0e-3f1c2a4b5c6d", "text": steer},
        {"type": "replay", "uuid": "2b0e8f0e-6b8a-4d1e-9d0e-3f1c2a4b5c6d"},
        {"type": "assistant", "content": [{"type": "text", "text": "Understood: the guard goes in `runner.py`, next to the budget check."}]},
    ]  # fmt: skip
    (folder / EVENTS_FILE).write_text("".join(json.dumps(e) + "\n" for e in events))
    dock = app.project_screen.chat_dock

    async def run_before(pilot) -> None:
        await settled(app, "right_curly_bracket", "j", "c")(pilot)
        await wait_for(pilot, lambda: len(dock.log.children) == 7)
        await pilot.pause(0.3)

    assert snap_compare(app, terminal_size=WIDE, run_before=run_before)


def test_the_log_of_a_build_that_ran_on_into_its_verification(
    make_app, snap_compare, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    done = job("PRE-336", "done", "verify")
    done.state.cost_usd = 0.17

    async def read_jobs(*_):
        return {"PRE-336": done}

    monkeypatch.setattr(tasks_module, "read_jobs", read_jobs)
    app = make_app()
    folder = job_folder(state_root(tmp_path), "PRE-336")
    folder.mkdir(parents=True)

    def ran(command: str) -> dict:
        return {
            "type": "assistant",
            "parent_tool_use_id": None,
            "content": [{"type": "tool_use", "name": "Bash", "input": command}],
        }

    def said(words: str) -> dict:
        return {
            "type": "assistant",
            "parent_tool_use_id": None,
            "content": [{"type": "text", "text": words}],
        }

    events = [
        {"type": "stage", "stage": "build", "at": NOW - 420},
        ran("cat README.md pyproject.toml"),
        {"type": "user", "parent_tool_use_id": None, "tool_results": 1},
        ran("ls .github"),
        {
            "type": "user",
            "parent_tool_use_id": None,
            "tool_results": 1,
            "tool_errors": 1,
        },
        {"type": "steer", "id": "a", "text": "keep it short"},
        said("Added a **Running the checks** section to `README.md`."),
        {"type": "stage", "stage": "verify", "at": NOW - 200},
        ran("uv run --frozen pytest -q"),
        {"type": "user", "parent_tool_use_id": None, "tool_results": 1},
        said("No problems found.\n\nVERDICT: pass"),
    ]
    (folder / EVENTS_FILE).write_text("".join(json.dumps(e) + "\n" for e in events))
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, "g", "l"))
