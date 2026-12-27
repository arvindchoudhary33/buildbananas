"""bananad end to end: a real server on a socket, and the client front ends use."""

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from bananad_harness import AT_GATE, TODO, WAIT, Running, next_event, next_line
from conftest import issue, job
from test_build_data import git
from test_chat_service import FakeSession
from test_tasks import serve, serve_jobs

from buildbananas.bananad import server as server_module
from buildbananas.bananad.client import BananadError
from buildbananas.bananad.protocol import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    REFUSED,
)
from buildbananas.bananad.server import (
    PROJECTS_FILE,
    Connection,
    Daemon,
    Spawner,
    listening_socket,
)
from buildbananas.bananad.units import service_unit, socket_unit
from buildbananas.core.models import Issue
from buildbananas.services import chat_service as chat_service_module
from buildbananas.services import tasks as tasks_module
from buildbananas.services.chat import TextChunk
from buildbananas.services.config import config_path
from buildbananas.services.worktree import ensure_worktree
from buildbananas.state.chat_files import ChatRecord, chat_path, save_chat
from buildbananas.state.job_files import EVENTS_FILE, job_folder


async def refused(call: Any) -> BananadError:
    with pytest.raises(BananadError) as raised:
        await call
    return raised.value


async def test_a_project_opens_with_its_tasks(running: Running) -> None:
    client = await running.client()
    snapshot = await client.call("project.open", path=str(running.repo / "src"))
    assert snapshot["project"] == str(running.repo)
    assert snapshot["workflow"]["gate"] == "In Review"
    assert snapshot["chat"]["open"] is False
    # Linear answers in the background; another open finds the same project.
    await running.opened()
    again = await client.call("project.open", path=str(running.repo))
    assert {i["identifier"] for i in again["issues"]} == {"PRE-2", "PRE-3"}
    assert again["issues"][0]["stage"] == "design"


async def test_an_unlinked_repo_opens_with_no_tasks_and_never_asks_linear(
    running: Running,
) -> None:
    config_path(str(running.repo)).unlink()
    client = await running.client()
    snapshot = await client.call("project.open", path=str(running.repo))
    assert snapshot["linked"] is False
    await client.call("project.refresh", project=str(running.repo))
    await asyncio.sleep(0.05)
    again = await client.call("project.open", path=str(running.repo))
    assert again["issues"] == []
    assert again["sync"]["source"] != "live"


async def test_a_path_outside_a_repo_is_refused(running: Running) -> None:
    client = await running.client()
    error = await refused(client.call("project.open", path="/elsewhere"))
    assert (error.code, error.message) == (REFUSED, "/elsewhere is not in a git repo")
    error = await refused(client.call("project.open", path="relative"))
    assert error.code == INVALID_PARAMS


async def test_no_linear_key_says_where_to_put_it(running: Running) -> None:
    running.daemon.env = {}
    client = await running.client()
    error = await refused(client.call("project.open", path=str(running.repo)))
    assert error.code == REFUSED
    assert error.message.startswith("LINEAR_API_KEY is not set.")
    assert f"Put it in {running.daemon.env_file}" in error.message


async def test_a_project_must_be_opened_first(running: Running) -> None:
    client = await running.client()
    error = await refused(client.call("subscribe", project="/nowhere"))
    assert error.message == "/nowhere is not open: call project.open first"


async def test_the_overview_lists_each_project_with_what_needs_you(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    client = await running.client()
    assert await client.call("projects.subscribe") == []
    watcher, project = await running.opened()
    event = await next_event(client, "projects")
    while event["projects"][0]["counts"]["waiting"] != 1:
        event = await next_event(client, "projects")
    assert await watcher.call("projects.list") == [
        {
            "path": project,
            "name": "repo",
            "counts": {"running": 0, "waiting": 1, "failed": 0},
            "error": None,
        }
    ]

    serve_jobs(
        monkeypatch,
        {"PRE-2": job("PRE-2", "running"), "PRE-3": job("PRE-3", "stalled")},
    )
    running.daemon.projects[project].tasks.poll_jobs()
    event = await next_event(client, "projects")
    while event["projects"][0]["counts"]["failed"] != 1:
        event = await next_event(client, "projects")
    assert event["projects"][0]["counts"] == {"running": 1, "waiting": 0, "failed": 1}

    await client.call("projects.unsubscribe")
    await watcher.call("projects.subscribe")
    serve_jobs(monkeypatch, {})
    running.daemon.projects[project].tasks.poll_jobs()
    event = await next_event(watcher, "projects")
    while event["projects"][0]["counts"]["running"] != 0:
        event = await next_event(watcher, "projects")
    # Anything sent to the client then would be read before this reply.
    await client.call("projects.list")
    while not client.events.empty():
        assert client.events.get_nowait()["type"] != "projects"


async def test_a_restarted_bananad_loads_every_project_it_knew(
    running: Running,
) -> None:
    _, project = await running.opened()
    file = running.daemon.state_root / PROJECTS_FILE
    known = json.loads(file.read_text())
    assert known["repos"] == [project]
    file.write_text(json.dumps({**known, "repos": [project, "/gone"]}))

    restarted = Daemon(
        {},
        running.daemon.env_file,
        state_root=running.daemon.state_root,
        cache_root=running.daemon.cache_root,
        poll_seconds=3600,
    )
    try:
        await restarted.load_known()
        listing = {entry["path"]: entry for entry in restarted.listing()}
        assert listing["/gone"]["error"] == "/gone is not a git repo any more"
        assert listing[project]["error"].startswith("LINEAR_API_KEY is not set.")
        assert listing[project]["counts"] is None

        # Fixed, it loads on the next open, and stays known once.
        restarted.env = {"LINEAR_API_KEY": "key"}
        await restarted.open(project)
        listing = {entry["path"]: entry for entry in restarted.listing()}
        assert listing[project]["error"] is None
        assert json.loads(file.read_text())["repos"] == [project, "/gone"]
    finally:
        await restarted.close()


async def test_a_forgotten_project_leaves_the_overview_until_opened_again(
    running: Running,
) -> None:
    client, project = await running.opened()
    other = await running.client()
    await other.call("subscribe", project=project)
    error = await refused(client.call("projects.forget", project=project))
    assert error.message == f"{project} is open in a front end: close it there first"

    await other.call("unsubscribe", project=project)
    # Its own subscription does not stand in the way.
    await client.call("subscribe", project=project)
    await client.call("projects.subscribe")
    assert await client.call("projects.forget", project=project) is None
    assert (await next_event(client, "projects"))["projects"] == []
    file = running.daemon.state_root / PROJECTS_FILE
    assert json.loads(file.read_text())["repos"] == []
    error = await refused(client.call("projects.forget", project=project))
    assert error.message == f"{project} is not a known project"

    await client.call("project.open", path=project)
    [entry] = (await next_event(client, "projects"))["projects"]
    assert entry["path"] == project


async def test_a_project_that_hits_a_bug_on_load_does_not_stop_bananad(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    await running.opened()
    restarted = Daemon(
        {"LINEAR_API_KEY": "key"},
        running.daemon.env_file,
        state_root=running.daemon.state_root,
        cache_root=running.daemon.cache_root,
        poll_seconds=3600,
    )

    def load(repo: str) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(restarted, "load", load)
    try:
        await restarted.load_known()
        [entry] = restarted.listing()
        assert entry["error"] == "bananad hit a bug loading it: boom"
    finally:
        await restarted.close()


async def test_subscribers_hear_what_changes(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    client, project = await running.opened()
    await client.call("subscribe", project=project)
    renamed = issue(2, "Two, renamed", "design")
    serve(monkeypatch, [renamed, AT_GATE])
    await client.call("project.refresh", project=project)
    event = await next_event(client, "issues")
    assert event["project"] == project
    assert [i["title"] for i in event["changed"]] == ["Two, renamed"]
    assert event["removed"] == []

    await client.call("unsubscribe", project=project)
    watcher = await running.client()
    await watcher.call("subscribe", project=project)
    serve(monkeypatch, [AT_GATE])
    await client.call("project.refresh", project=project)
    assert (await next_event(watcher, "issues"))["removed"] == ["PRE-2"]
    # Anything sent to the client then would be read before this reply.
    await client.call("project.open", path=str(running.repo))
    while not client.events.empty():
        assert client.events.get_nowait()["type"] != "issues"


async def test_an_action_says_its_question_first_and_checks_again_when_run(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    client, project = await running.opened()
    check = await client.call(
        "action.check", project=project, command="approve", task="PRE-2"
    )
    assert check == {
        "problem": "PRE-2 is not waiting at a gate (Todo)",
        "confirm": None,
    }
    error = await refused(
        client.call("action.run", project=project, command="approve", task="PRE-2")
    )
    assert (error.code, error.message) == (REFUSED, check["problem"])

    check = await client.call(
        "action.check", project=project, command="comment", task="PRE-2", arg="Hi"
    )
    assert check["problem"] is None
    assert "PRE-2" in check["confirm"]

    error = await refused(
        client.call("action.run", project=project, command="comment", task="PRE-2")
    )
    assert (error.code, error.message) == (INVALID_PARAMS, "comment needs a text")

    posted: list[tuple[str, str]] = []

    async def add_comment(api_key: str, target: Issue, body: str) -> None:
        posted.append((target.identifier, body))

    monkeypatch.setattr(tasks_module, "add_comment", add_comment)
    done = await client.call(
        "action.run", project=project, command="comment", task="PRE-2", arg="Hi"
    )
    assert done == {"done": "Commented on PRE-2", "warning": None, "task": "PRE-2"}
    # Your own comment, untagged, unlike the console's.
    assert posted == [("PRE-2", "Hi")]

    error = await refused(client.call("action.run", project=project, command="quit"))
    assert (error.code, error.message) == (INVALID_PARAMS, "Not an action: quit")


async def test_the_open_chat_is_shared_by_every_front_end(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    session = FakeSession()

    async def open_task_chat(*args: object) -> FakeSession:
        return session

    monkeypatch.setattr(chat_service_module, "open_task_chat", open_task_chat)
    first, project = await running.opened()
    second = await running.client()
    await first.call("subscribe", project=project)
    await second.call("subscribe", project=project)

    state = await first.call("chat.open", project=project, task="PRE-2")
    assert (state["identifier"], state["state"]) == ("PRE-2", "opening")
    for client in (first, second):
        assert (await next_line(client, "changed"))["chat"]["status"] == "ready"

    await second.call("chat.send", project=project, text="Hello")
    said = await next_line(first, "said")
    assert said["line"] == {"kind": "said", "text": "Hello"}
    await next_line(first, "changed")
    assert session.sent == ["Hello"]

    await first.call("chat.close", project=project)
    assert (await next_line(second, "closed"))["chat"]["open"] is False
    error = await refused(second.call("chat.send", project=project, text="Hi"))
    assert error.message == "No chat is open"


async def test_a_front_end_that_joins_late_gets_the_chat_so_far(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    async def open_task_chat(*args: object) -> FakeSession:
        return FakeSession()

    monkeypatch.setattr(chat_service_module, "open_task_chat", open_task_chat)
    first, project = await running.opened()
    await first.call("subscribe", project=project)
    await first.call("chat.open", project=project, task="PRE-2")
    await next_line(first, "changed")
    await first.call("chat.send", project=project, text="Hello")
    chats = running.daemon.projects[project].chats
    chats.deliver(chats.generation, TextChunk("Hi, "))
    chats.deliver(chats.generation, TextChunk("there."))

    second = await running.client()
    snapshot = await second.call("subscribe", project=project)
    assert snapshot["transcript"] == [
        {"kind": "said", "text": "Hello"},
        {"kind": "text_chunk", "text": "Hi, there."},
    ]


async def test_a_tasks_log_is_read_on_from_where_the_last_read_ended(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    building = job("PRE-2", "running")
    serve_jobs(monkeypatch, {"PRE-2": building})
    client, project = await running.opened()
    tasks = running.daemon.projects[project].tasks
    await tasks.load_jobs()
    folder = job_folder(tasks.jobs_root, "PRE-2")
    folder.mkdir(parents=True, exist_ok=True)
    first, second = {"type": "one"}, {"type": "two"}
    path = folder / EVENTS_FILE
    path.write_text(json.dumps(first) + "\n")

    log = await client.call("task.log", project=project, task="PRE-2")
    assert log["started_at"] == building.state.started_at
    assert (log["events"], log["restart"]) == ([first], True)
    path.write_text(path.read_text() + json.dumps(second) + "\n")
    more = await client.call(
        "task.log",
        project=project,
        task="PRE-2",
        started_at=log["started_at"],
        offset=log["offset"],
    )
    assert (more["events"], more["restart"]) == ([second], False)

    # What was read belongs to another run: this one is read from the start.
    other = await client.call(
        "task.log",
        project=project,
        task="PRE-2",
        started_at=log["started_at"] + 1,
        offset=more["offset"],
    )
    assert (other["events"], other["restart"]) == ([first, second], True)

    assert await client.call("task.log", project=project, task="PRE-3") is None
    error = await refused(
        client.call("task.log", project=project, task="PRE-2", offset=-1)
    )
    assert (error.code, error.message) == (
        INVALID_PARAMS,
        "offset must be a whole number, 0 or more",
    )


async def test_a_task_reaching_the_gate_is_notified_once(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    said: list[tuple[str, str]] = []
    first = asyncio.Event()

    async def notify(project: str, text: str) -> None:
        said.append((project, text))
        first.set()

    running.daemon.notify = notify
    client, project = await running.opened()
    await asyncio.sleep(0.05)
    assert said == []

    serve(
        monkeypatch, [TODO, AT_GATE, issue(4, "Four", "design", "In Review", "started")]
    )
    await client.call("project.refresh", project=project)
    async with asyncio.timeout(WAIT):
        await first.wait()
    await asyncio.sleep(0.05)
    assert said == [("repo", "2 tasks waiting for you")]


async def test_a_tasks_transcript_is_its_run_as_markdown(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    building = job("PRE-2", "running")
    serve_jobs(monkeypatch, {"PRE-2": building})
    client, project = await running.opened()
    tasks = running.daemon.projects[project].tasks
    await tasks.load_jobs()
    folder = job_folder(tasks.jobs_root, "PRE-2")
    folder.mkdir(parents=True, exist_ok=True)
    said = {"type": "assistant", "content": [{"type": "text", "text": "Looking."}]}
    (folder / EVENTS_FILE).write_text(json.dumps(said) + "\n")

    run = await client.call("task.transcript", project=project, task="PRE-2")
    assert "Looking." in run["text"]
    assert run["active"] is True

    assert await client.call("task.transcript", project=project, task="PRE-3") is None


async def test_a_tasks_diff_is_what_its_worktree_changed(running: Running) -> None:
    client, project = await running.opened()
    git(running.repo, "init", "-q")
    (running.repo / "kept.py").write_text("a\nb\n")
    git(running.repo, "add", ".")
    git(running.repo, "commit", "-q", "-m", "start")

    assert await client.call("task.diff", project=project, task="PRE-2") is None

    worktree = await ensure_worktree(str(running.repo), "PRE-2")
    assert await client.call("task.diff", project=project, task="PRE-2") == ""
    (worktree.path / "kept.py").write_text("a\nc\n")
    (worktree.path / "new.py").write_text("x\n")
    diff = await client.call("task.diff", project=project, task="PRE-2")
    assert "-b\n+c\n" in diff
    assert "+++ b/new.py\n" in diff

    error = await refused(client.call("task.diff", project=project, task="PRE-99"))
    assert error.message == "PRE-99 is not on the board"


async def test_an_answer_reaches_the_question_it_names(running: Running) -> None:
    client, project = await running.opened()
    chats = running.daemon.projects[project].chats
    first = asyncio.create_task(chats.ask("One", "First?"))
    second = asyncio.create_task(chats.ask("Two", "Second?"))
    await asyncio.sleep(0)
    one, two = (question.id for question in chats.questions)

    state = await client.call("chat.answer", project=project, question=two, yes=True)
    assert await second is True
    assert not first.done()
    assert [question["id"] for question in state["questions"]] == [one]
    error = await refused(
        client.call("chat.answer", project=project, question=two, yes=True)
    )
    assert error.message == "No question is waiting"
    await client.call("chat.answer", project=project, yes=False)
    assert await first is False


async def test_a_chat_on_a_task_with_no_stage_chat_is_refused(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    verify = issue(4, "Four", "verify")
    serve(monkeypatch, [verify])
    client, project = await running.opened()
    error = await refused(client.call("chat.open", project=project, task="PRE-4"))
    assert error.message == "PRE-4 has no stage chat: ask the console about it"
    error = await refused(client.call("chat.answer", project=project, yes=True))
    assert error.message == "No question is waiting"


async def test_bad_messages_get_the_specs_errors(running: Running) -> None:
    replies = await running.raw(
        "{not json",
        "[]",
        json.dumps({"jsonrpc": "2.0", "method": 1, "id": 7}),
        json.dumps({"jsonrpc": "2.0", "method": "no.such", "id": 8}),
        json.dumps({"jsonrpc": "2.0", "method": "subscribe", "params": [1], "id": 9}),
        # Notifications get nothing back, even when they fail.
        json.dumps({"jsonrpc": "2.0", "method": "no.such"}),
        json.dumps([{"jsonrpc": "2.0", "method": "no.such"}]),
        expect=5,
    )
    codes = sorted((r["id"] or 0, r["error"]["code"]) for r in replies)
    assert codes == [
        (0, PARSE_ERROR),
        (0, INVALID_REQUEST),
        (7, INVALID_REQUEST),
        (8, METHOD_NOT_FOUND),
        (9, INVALID_PARAMS),
    ]


async def test_a_batch_gets_one_reply_per_request(running: Running) -> None:
    batch = [
        {"jsonrpc": "2.0", "method": "no.such", "id": 1},
        {"jsonrpc": "2.0", "method": "no.such"},
        {"foo": "boo"},
        {"jsonrpc": "2.0", "method": "subscribe", "params": {}, "id": 2},
    ]
    [replies] = await running.raw(json.dumps(batch), expect=1)
    assert sorted((r["id"] or 0, r["error"]["code"]) for r in replies) == [
        (0, INVALID_REQUEST),
        (1, METHOD_NOT_FOUND),
        (2, INVALID_PARAMS),
    ]


class StuckWriter:
    """A front end that stopped reading: nothing written ever drains."""

    def __init__(self) -> None:
        self.closed = False

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        await asyncio.Event().wait()

    def close(self) -> None:
        self.closed = True


async def test_a_front_end_that_stops_reading_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_module, "SEND_QUEUE_LIMIT", 2)
    writer = StuckWriter()
    connection = Connection(writer)
    writing = asyncio.create_task(connection.write_all())
    for n in range(4):
        connection.send({"n": n})
        await asyncio.sleep(0)
    assert connection.closed and writer.closed
    writing.cancel()


async def test_work_that_fails_is_told_and_the_daemon_goes_on() -> None:
    failures: list[tuple[str, str]] = []
    spawn = Spawner(lambda group, error: failures.append((group, str(error))))

    async def broken() -> None:
        raise RuntimeError("boom")

    async def forever() -> None:
        await asyncio.Event().wait()

    spawn(forever, "loop", exclusive=True)
    [first] = spawn.groups["loop"]
    spawn(broken, "loop", exclusive=True)
    await asyncio.sleep(0.01)
    assert first.cancelled()
    assert failures == [("loop", "boom")]
    await spawn.close()


def test_the_socket_bananad_binds_is_yours_alone(short_dir: Path) -> None:
    env = {"XDG_RUNTIME_DIR": str(short_dir / "run")}
    listener, bound = listening_socket(env)
    try:
        assert bound == short_dir / "run" / "buildbananas" / "bananad.sock"
        assert stat.S_IMODE(bound.stat().st_mode) == 0o600
        assert stat.S_IMODE(bound.parent.stat().st_mode) == 0o700
        with pytest.raises(OSError, match="already running"):
            listening_socket(env)
    finally:
        listener.close()
    # Left behind by a daemon that died: taken over.
    listening_socket(env)[0].close()


def test_systemd_must_pass_exactly_one_socket() -> None:
    # No runtime folder: a socket systemd passes needs no path.
    env = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "2"}
    with pytest.raises(OSError, match="exactly one socket"):
        listening_socket(env)


def test_the_units_quote_what_systemd_would_expand() -> None:
    unit = service_unit(
        '/home/me/100% "py"/bin/py$thon',
        {"PATH": "/a b/bin:/usr/bin", "XDG_STATE_HOME": "", "HOME": "/home/me"},
    )
    assert (
        'ExecStart="/home/me/100%% \\"py\\"/bin/py$$thon" -m buildbananas.bananad'
        in unit
    )
    assert 'Environment="PATH=/a b/bin:/usr/bin"\n' in unit
    assert "XDG_STATE_HOME" not in unit and "HOME=" not in unit
    assert "Type=exec" in unit
    assert "ListenStream=%t/buildbananas/bananad.sock" in socket_unit()
    assert "SocketMode=0600" in socket_unit()


async def test_the_chats_list_has_running_agents_then_saved_chats_then_the_console(
    monkeypatch: pytest.MonkeyPatch, running: Running
) -> None:
    serve_jobs(monkeypatch, {"PRE-2": job("PRE-2", "running")})
    client, project = await running.opened()
    await running.daemon.projects[project].tasks.load_jobs()
    root = running.daemon.state_root
    save_chat(root, "PRE-3", "design", ChatRecord("older", None, 1.5, 0.5))
    save_chat(root, "PRE-3", "build", ChatRecord("newer", None, 2.0, 0.75))
    later = chat_path(root, "PRE-3", "build").stat().st_mtime + 10
    os.utime(chat_path(root, "PRE-3", "build"), (later, later))
    save_chat(root, "PRE-99", "design", ChatRecord("gone", None, 1.0, 1.0))

    chats = await client.call("chats.list", project=project)

    assert [(c["identifier"], c["live"]) for c in chats] == [
        ("PRE-2", True),
        ("PRE-3", False),
        (None, False),
    ]
    saved = chats[1]
    assert (saved["stage"], saved["spent_usd"], saved["open"]) == ("build", 0.75, False)
    assert saved["title"] == "Three"
    assert chats[2]["console"] is True
    assert chats[2]["updated_at"] is None
