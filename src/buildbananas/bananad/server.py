"""bananad: the service layer behind a Unix socket, for every project and front end.

systemd starts it when a front end first connects (`units.py`), and it stays up so
an open chat outlives any front end. Each project is its repo's services, loaded
when a front end first opens it and again each time bananad starts, so the
overview shows every project; every front end shares its one open chat.
"""

import asyncio
import contextlib
import logging
import os
import signal
import socket
import sys
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from functools import partial
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from buildbananas.bananad import wire
from buildbananas.bananad.notify import Notify, needs_you, notify_send
from buildbananas.bananad.protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    LINE_LIMIT,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    REFUSED,
    Request,
    RpcError,
    decode,
    encode,
    error,
    notification,
    parse_request,
    result,
    socket_path,
    valid_id,
)
from buildbananas.core.models import Issue
from buildbananas.core.settings import Settings, SettingsError, read_settings
from buildbananas.core.transcript import transcript
from buildbananas.core.workflow import ConfigError, Workflow
from buildbananas.services.chat_service import ChatService, Line
from buildbananas.services.config import is_linked, read_workflow
from buildbananas.services.linear import LinearError
from buildbananas.services.project import ACTION_ERRORS, ACTIONS, ProjectService
from buildbananas.services.tasks import TaskService, Work
from buildbananas.services.worktree import WorktreeError, main_worktree, task_diff
from buildbananas.state import cache as cache_files
from buildbananas.state import job_files
from buildbananas.state.cache import Cache
from buildbananas.state.chat_files import console_saved_at, saved_chats
from buildbananas.state.files import (
    WriteError,
    project_folder,
    read_json,
    write_json,
)
from buildbananas.state.store import Counts, Event, ProjectEntry, Store

log = logging.getLogger(__name__)

JOB_POLL_SECONDS = 2.0
# Messages waiting for a front end that stopped reading; past this it is dropped,
# and gets everything again from `subscribe` when it reconnects.
SEND_QUEUE_LIMIT = 10_000
# The first descriptor systemd passes (sd_listen_fds(3)).
LISTEN_FDS_START = 3
LISTEN_ENV = ("LISTEN_PID", "LISTEN_PIDFDID", "LISTEN_FDS", "LISTEN_FDNAMES")
ENV_HINT = "Put it in {path} and run: systemctl --user restart bananad"
PROJECTS_FILE = "projects.json"
PROJECTS_VERSION = 1


class Spawner:
    """Background work in asyncio tasks, by group, like the TUI's workers.

    The daemon outlives any one bug: an error that escapes work is logged and told
    to the project's front ends, even for `fatal` work.
    """

    def __init__(self, failed: Callable[[str, BaseException], None]) -> None:
        self.failed = failed
        self.groups: defaultdict[str, set[asyncio.Task[None]]] = defaultdict(set)

    def __call__(
        self, work: Work, group: str, *, exclusive: bool = False, fatal: bool = True
    ) -> None:
        running = self.groups[group]
        if exclusive:
            for task in running:
                task.cancel()
        task = asyncio.create_task(work())
        running.add(task)
        task.add_done_callback(partial(self._done, group))

    def _done(self, group: str, task: asyncio.Task[None]) -> None:
        self.groups[group].discard(task)
        if not task.cancelled() and (escaped := task.exception()):
            self.failed(group, escaped)

    async def close(self) -> None:
        running = [task for group in self.groups.values() for task in group]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


class Connection:
    """One front end: what it is sent waits in order in a queue a writer drains."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(SEND_QUEUE_LIMIT)
        self.closed = False

    def send(self, message: object) -> None:
        if self.closed:
            return
        try:
            self.queue.put_nowait(encode(message))
        except asyncio.QueueFull:
            log.warning("Dropped a front end that stopped reading")
            self.close()

    async def write_all(self) -> None:
        try:
            while True:
                data = await self.queue.get()
                self.writer.write(data)
                await self.writer.drain()
        except ConnectionError:
            self.close()

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.writer.close()


class Project:
    """One repo's services in the daemon, and the front ends that follow them."""

    def __init__(
        self,
        repo: str,
        settings: Settings,
        workflow: Workflow,
        state_root: Path,
        cache_root: Path,
        poll_seconds: float,
        counts_changed: Callable[[], None],
    ) -> None:
        self.key = repo
        # An unlinked repo shows no tasks: it would be another project's.
        self.linked = is_linked(repo)
        self.poll_seconds = poll_seconds
        self.counts_changed = counts_changed
        self.spawner = Spawner(self.failed)
        tasks = TaskService(
            settings.api_key,
            workflow,
            repo,
            Store(workflow),
            Cache(project_folder(cache_root, workflow.project, repo)),
            state_root,
            settings.stall_minutes,
            self.spawner,
        )
        self.service = ProjectService(
            tasks, ChatService(tasks, settings.chat_budget_usd)
        )
        self.subscribers: set[Connection] = set()
        self.counts = Counts()
        self.live = False
        self._poller: asyncio.Task[None] | None = None
        tasks.store.subscribe(self._on_store)
        self.chats.subscribe(self._on_chat)

    @property
    def tasks(self) -> TaskService:
        return self.service.tasks

    @property
    def chats(self) -> ChatService:
        return self.service.chats

    def start(self) -> None:
        if self.linked:
            self.tasks.load_cache()
            self.tasks.refresh()
        self._poller = asyncio.create_task(self._poll())

    async def _poll(self) -> None:
        while True:
            self.tasks.poll_jobs()
            await asyncio.sleep(self.poll_seconds)

    async def close(self) -> None:
        if self._poller:
            self._poller.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poller
        await self.chats.shut_down()
        await self.spawner.close()

    def _on_store(self, event: Event) -> None:
        payload = wire.store_event(event, self.service.store)
        if payload is not None:
            self.publish(payload)
        store = self.service.store
        first_live = not self.live and store.sync.source == "live"
        self.live = self.live or first_live
        if store.counts != self.counts or first_live:
            self.counts = store.counts
            self.counts_changed()

    def _on_chat(self, generation: int, line: Line) -> None:
        if generation != self.chats.generation:
            return
        self.publish(
            {
                "type": "chat",
                "line": wire.chat_line(line),
                "chat": wire.chat_state(self.chats),
            }
        )

    def publish(self, payload: Mapping[str, Any]) -> None:
        message = notification("event", {"project": self.key, **payload})
        for connection in list(self.subscribers):
            connection.send(message)

    def failed(self, group: str, escaped: BaseException) -> None:
        log.error("Work in %s failed", group, exc_info=escaped)
        self.service.store.notice(f"bananad hit a bug in {group}: {escaped}", "error")


Handler = Callable[[Connection, Mapping[str, Any]], Awaitable[Any]]


class Daemon:
    def __init__(
        self,
        env: Mapping[str, str],
        env_file: Path,
        state_root: Path | None = None,
        cache_root: Path | None = None,
        poll_seconds: float = JOB_POLL_SECONDS,
        notify: Notify | None = None,
    ) -> None:
        self.env = env
        self.env_file = env_file
        self.state_root = state_root or job_files.default_root()
        self.cache_root = cache_root or cache_files.default_root()
        self.poll_seconds = poll_seconds
        self.notify = notify
        # What each project had waiting when it last changed, to tell what is new.
        self.announced: dict[str, Counts] = {}
        self.projects: dict[str, Project] = {}
        # Known projects that did not load, and why.
        self.broken: dict[str, str] = {}
        # Front ends that follow the overview of every project.
        self.watchers: set[Connection] = set()
        self.connections: set[Connection] = set()
        self.requests: set[asyncio.Task[None]] = set()
        self._opening = asyncio.Lock()
        self.methods: dict[str, Handler] = {
            "projects.list": self.projects_list,
            "projects.subscribe": self.projects_subscribe,
            "projects.unsubscribe": self.projects_unsubscribe,
            "projects.forget": self.projects_forget,
            "project.open": self.project_open,
            "project.refresh": self.project_refresh,
            "subscribe": self.subscribe,
            "unsubscribe": self.unsubscribe,
            "task.comments": self.task_comments,
            "task.log": self.task_log,
            "task.transcript": self.task_transcript,
            "task.diff": self.task_diff,
            "action.check": self.action_check,
            "action.run": self.action_run,
            "chats.list": self.chats_list,
            "chat.open": self.chat_open,
            "chat.console": self.chat_console,
            "chat.clarify": self.chat_clarify,
            "chat.send": self.chat_send,
            "chat.interrupt": self.chat_interrupt,
            "chat.final": self.chat_final,
            "chat.post": self.chat_post,
            "chat.answer": self.chat_answer,
            "chat.reply": self.chat_reply,
            "chat.close": self.chat_close,
        }

    @property
    def projects_file(self) -> Path:
        return self.state_root / PROJECTS_FILE

    async def load_known(self) -> None:
        """Load every project a front end ever opened."""
        async with self._opening:
            for repo in known_repos(self.projects_file):
                if repo in self.projects:
                    continue
                if await main_worktree(repo) != repo:
                    self.broken[repo] = f"{repo} is not a git repo any more"
                    continue
                try:
                    project = self.load(repo)
                    project.start()
                except RpcError as failure:
                    self.broken[repo] = failure.message
                    continue
                except Exception as failure:
                    # One project's bug must not stop bananad, or systemd restarts
                    # it into the same bug for good.
                    log.exception("Could not load %s", repo)
                    self.broken[repo] = f"bananad hit a bug loading it: {failure}"
                    continue
                self.projects[repo] = project
            self.projects_changed()

    async def close(self) -> None:
        for connection in list(self.connections):
            connection.close()
        for task in self.requests:
            task.cancel()
        await asyncio.gather(*self.requests, return_exceptions=True)
        for project in self.projects.values():
            await project.close()

    async def connected(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        connection = Connection(writer)
        self.connections.add(connection)
        writing = asyncio.create_task(connection.write_all())
        try:
            while not connection.closed:
                try:
                    line = await reader.readline()
                except (ValueError, ConnectionError):
                    # A line over the limit, or the front end went away.
                    break
                if not line:
                    break
                if line.strip():
                    self.start(self.answer(connection, line))
        finally:
            self.connections.discard(connection)
            self.watchers.discard(connection)
            for project in self.projects.values():
                project.subscribers.discard(connection)
            connection.close()
            writing.cancel()
            await asyncio.gather(writing, return_exceptions=True)

    def start(self, request: Coroutine[Any, Any, None]) -> None:
        """Each request runs on its own, so a long one blocks no other. It runs on
        if its front end goes: an action the user confirmed is not left half done."""
        task = asyncio.create_task(request)
        self.requests.add(task)
        task.add_done_callback(self.requests.discard)

    async def answer(self, connection: Connection, line: bytes) -> None:
        reply = await self.reply_to(connection, line)
        if reply is not None:
            connection.send(reply)

    async def reply_to(self, connection: Connection, line: bytes) -> Any:
        try:
            data = decode(line)
        except ValueError:
            return error(None, PARSE_ERROR, "Parse error")
        if not isinstance(data, list):
            return await self.reply_one(connection, data)
        if not data:
            return error(None, INVALID_REQUEST, "Invalid Request")
        replies = await asyncio.gather(
            *(self.reply_one(connection, item) for item in data)
        )
        # A batch of notifications gets nothing back, not an empty array.
        return [reply for reply in replies if reply is not None] or None

    async def reply_one(self, connection: Connection, item: object) -> Any:
        try:
            request = parse_request(item)
        except RpcError as failure:
            given = item.get("id") if isinstance(item, dict) else None
            if (
                isinstance(item, dict)
                and "id" not in item
                and failure.code != INVALID_REQUEST
            ):
                return None
            return error(
                given if valid_id(given) else None, failure.code, failure.message
            )
        try:
            value = await self.call(connection, request)
        except RpcError as failure:
            return (
                None
                if request.notification
                else error(request.id, failure.code, failure.message)
            )
        except Exception:
            log.exception("%s failed", request.method)
            return (
                None
                if request.notification
                else error(request.id, INTERNAL_ERROR, "Internal error")
            )
        return None if request.notification else result(request.id, value)

    async def call(self, connection: Connection, request: Request) -> Any:
        handler = self.methods.get(request.method)
        if handler is None:
            raise RpcError(METHOD_NOT_FOUND, "Method not found")
        return await handler(connection, request.params)

    async def projects_list(self, _: Connection, params: Mapping[str, Any]) -> Any:
        return self.listing()

    async def projects_subscribe(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> Any:
        self.watchers.add(connection)
        return self.listing()

    async def projects_unsubscribe(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> Any:
        self.watchers.discard(connection)
        return None

    async def projects_forget(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> Any:
        """Stop loading a project; its agents keep running, and opening it again
        brings it back."""
        key = text(params, "project")
        async with self._opening:
            project = self.projects.get(key)
            if project is None and key not in self.broken:
                raise RpcError(REFUSED, f"{key} is not a known project")
            # Its own front end may not have heard it left the project yet.
            if project is not None and project.subscribers - {connection}:
                raise RpcError(
                    REFUSED, f"{key} is open in a front end: close it there first"
                )
            self.broken.pop(key, None)
            if project is not None:
                del self.projects[key]
                self.announced.pop(key, None)
                await project.close()
            self.remember()
        self.projects_changed()
        return None

    async def project_open(self, _: Connection, params: Mapping[str, Any]) -> Any:
        project = await self.open(text(params, "path"))
        return wire.snapshot(project.service, project.key, project.linked)

    async def open(self, path: str) -> Project:
        if not os.path.isabs(path):
            raise RpcError(INVALID_PARAMS, f"path must be absolute, got {path!r}")
        repo = await main_worktree(path)
        if repo is None:
            raise RpcError(REFUSED, f"{path} is not in a git repo")
        async with self._opening:
            return self.projects.get(repo) or self.add(repo)

    def add(self, repo: str) -> Project:
        known = repo in self.broken
        try:
            project = self.load(repo)
        except RpcError as failure:
            if known:
                self.broken[repo] = failure.message
                self.projects_changed()
            raise
        self.broken.pop(repo, None)
        self.projects[repo] = project
        project.start()
        if not known:
            self.remember()
        self.projects_changed()
        return project

    def remember(self) -> None:
        repos = sorted(self.projects.keys() | self.broken.keys())
        try:
            write_json(
                self.state_root,
                self.projects_file,
                PROJECTS_VERSION,
                {"repos": repos},
            )
        except WriteError as failure:
            log.error(
                "%s: the overview will not show new projects after a restart", failure
            )

    def listing(self) -> list[wire.Json]:
        entries = [
            ProjectEntry(key, Path(key).name, project.service.store.counts, None)
            for key, project in self.projects.items()
        ] + [
            ProjectEntry(key, Path(key).name, None, error)
            for key, error in self.broken.items()
        ]
        entries.sort(key=lambda entry: (entry.name, entry.path))
        return [wire.project_entry(entry) for entry in entries]

    def counts_changed(self) -> None:
        if self.notify:
            for key, project in self.projects.items():
                if not project.live:
                    continue
                # What waited when the project first loaded from Linear is not news.
                now = project.service.store.counts
                said = needs_you(self.announced.get(key, now), now)
                self.announced[key] = now
                if said:
                    self.start(self.notify(Path(key).name, said))
        self.projects_changed()

    def projects_changed(self) -> None:
        if not self.watchers:
            return
        message = notification(
            "event", {"type": "projects", "projects": self.listing()}
        )
        for connection in list(self.watchers):
            connection.send(message)

    def load(self, repo: str) -> Project:
        try:
            settings = read_settings(self.env)
        except SettingsError as failure:
            hint = ENV_HINT.format(path=self.env_file)
            raise RpcError(REFUSED, f"{failure}. {hint}") from failure
        try:
            workflow = read_workflow(repo)
        except ConfigError as failure:
            raise RpcError(REFUSED, str(failure)) from failure
        return Project(
            repo,
            settings,
            workflow,
            self.state_root,
            self.cache_root,
            self.poll_seconds,
            self.counts_changed,
        )

    def project(self, params: Mapping[str, Any]) -> Project:
        key = text(params, "project")
        project = self.projects.get(key)
        if project is None:
            raise RpcError(REFUSED, f"{key} is not open: call project.open first")
        return project

    def issue(self, project: Project, params: Mapping[str, Any]) -> Issue:
        identifier = text(params, "task")
        issue = project.service.store.issues.get(identifier)
        if issue is None:
            raise RpcError(REFUSED, f"{identifier} is not on the board")
        return issue

    def maybe_issue(self, project: Project, params: Mapping[str, Any]) -> Issue | None:
        return self.issue(project, params) if params.get("task") is not None else None

    async def project_refresh(self, _: Connection, params: Mapping[str, Any]) -> Any:
        project = self.project(params)
        if project.linked:
            project.tasks.refresh()
        return None

    async def subscribe(self, connection: Connection, params: Mapping[str, Any]) -> Any:
        project = self.project(params)
        # No await between the snapshot and joining, so no event falls between.
        project.subscribers.add(connection)
        return wire.snapshot(project.service, project.key, project.linked)

    async def unsubscribe(
        self, connection: Connection, params: Mapping[str, Any]
    ) -> Any:
        self.project(params).subscribers.discard(connection)
        return None

    async def task_comments(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """The task's comments: from Linear when `fresh` or none are held, and
        only those held, or null, when `cached`."""
        project = self.project(params)
        issue = self.issue(project, params)
        comments = project.service.store.comments.get(issue.identifier)
        if flag(params, "cached"):
            return (
                None if comments is None else [wire.comment_json(c) for c in comments]
            )
        if comments is None or flag(params, "fresh"):
            try:
                comments = tuple(await project.tasks.fetch_comments(issue))
            except LinearError as failure:
                raise RpcError(REFUSED, str(failure)) from failure
        return [wire.comment_json(comment) for comment in comments]

    async def task_log(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """What the task's job wrote after `offset` in the run that started at
        `started_at`; another run, or a log that started over, is read from 0."""
        project = self.project(params)
        issue = self.issue(project, params)
        job = project.service.store.jobs.get(issue.identifier)
        if job is None:
            return None
        started_at = job.state.started_at
        offset = count(params, "offset")
        if params.get("started_at") != started_at:
            offset = 0
        events, offset, restart = await asyncio.to_thread(
            job_files.read_log, project.tasks.jobs_root, issue.identifier, offset
        )
        return {
            "started_at": started_at,
            "events": events,
            "offset": offset,
            "restart": restart,
        }

    async def task_transcript(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """The task's job run as markdown, whole, as the TUI's Log tab shows it;
        null when the task has no job."""
        project = self.project(params)
        issue = self.issue(project, params)
        job = project.service.store.jobs.get(issue.identifier)
        if job is None:
            return None
        events, _, _ = await asyncio.to_thread(
            job_files.read_log, project.tasks.jobs_root, issue.identifier, 0
        )
        return {"text": transcript(events, job), "active": job.active}

    async def task_diff(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """What the task's worktree changed, as a unified diff; null while it has none."""
        project = self.project(params)
        issue = self.issue(project, params)
        if not project.tasks.repo:
            raise RpcError(REFUSED, "No repo is set, so there is no worktree to diff")
        try:
            return await task_diff(project.tasks.repo, issue.identifier)
        except WorktreeError as failure:
            raise RpcError(REFUSED, str(failure)) from failure

    def checked(
        self, project: Project, params: Mapping[str, Any], allowed: tuple[str, ...]
    ) -> tuple[str, Issue | None, str | None, str | None]:
        """The command, its task and argument, and why it cannot run now."""
        command_id = text(params, "command")
        if command_id not in allowed:
            raise RpcError(INVALID_PARAMS, f"Not an action: {command_id}")
        command = project.service.commands[command_id]
        issue = self.maybe_issue(project, params)
        arg = optional_text(params, "arg")
        problem = command.available(project.service.context_for(issue))
        return command_id, issue, arg, problem

    async def action_check(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """Whether the action can run now, and the question to ask before it does."""
        project = self.project(params)
        command_id, issue, arg, problem = self.checked(
            project, params, (*ACTIONS, "post")
        )
        confirm = project.service.commands[command_id].confirm
        question = None
        if problem is None and confirm is not None:
            question = confirm(project.service.context_for(issue), arg)
            if description := optional_text(params, "description"):
                question = f"{question}\n\n{description}"
        return {"problem": problem, "confirm": question}

    async def action_run(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """Run the action the user confirmed: its rules are checked again first."""
        project = self.project(params)
        command_id, issue, arg, problem = self.checked(project, params, ACTIONS)
        if problem:
            raise RpcError(REFUSED, problem)
        wanted = project.service.commands[command_id].arg
        if wanted and arg is None:
            raise RpcError(INVALID_PARAMS, f"{command_id} needs a {wanted}")
        description = optional_text(params, "description")
        warning = None
        task = issue.identifier if issue else None
        try:
            if command_id == "new_task":
                task, done = await project.service.create_task(
                    arg or "", description or ""
                )
            elif command_id == "run" and issue is not None:
                done, warning = await project.service.run(issue)
            else:
                done = await project.service.perform(
                    command_id, issue, arg, console=False, description=description
                )
        except ACTION_ERRORS as failure:
            raise RpcError(REFUSED, str(failure)) from failure
        return {"done": done, "warning": warning, "task": task}

    async def chats_list(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """Every chat the project has: running agents first, then the most recently
        used, and the console."""
        project = self.project(params)
        saved = await asyncio.to_thread(saved_chats, self.state_root)
        console_at = await asyncio.to_thread(
            console_saved_at, self.state_root, project.tasks.workflow.project
        )
        return wire.chat_list(project.service.store, project.chats, saved, console_at)

    async def chat_open(self, _: Connection, params: Mapping[str, Any]) -> Any:
        project = self.project(params)
        refuse(project.service.open_chat(self.issue(project, params)))
        return wire.chat_state(project.chats)

    async def chat_console(self, _: Connection, params: Mapping[str, Any]) -> Any:
        project = self.project(params)
        refuse(project.service.open_console_chat(flag(params, "fresh")))
        return wire.chat_state(project.chats)

    async def chat_clarify(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """Open a fresh console that talks `idea` through before creating a task."""
        project = self.project(params)
        idea = text(params, "idea")
        if not idea.strip():
            raise RpcError(INVALID_PARAMS, "idea is empty")
        refuse(project.service.clarify(idea))
        return wire.chat_state(project.chats)

    async def chat_send(self, _: Connection, params: Mapping[str, Any]) -> Any:
        project = self.project(params)
        message = text(params, "text")
        if not message.strip():
            raise RpcError(INVALID_PARAMS, "text is empty")
        refuse(project.chats.send(message) if project.chats.is_open else NO_CHAT)
        return None

    async def chat_interrupt(self, _: Connection, params: Mapping[str, Any]) -> Any:
        return {"stopped": self.project(params).chats.interrupt()}

    async def chat_final(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """Ask for the final, which `final_ready` then says passed its check."""
        chats = self.project(params).chats
        if not chats.is_open:
            raise RpcError(REFUSED, NO_CHAT)
        if chats.final is None:
            refuse(chats.ask_for_final())
        return wire.chat_state(chats)

    async def chat_post(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """Post the checked final, once the user answered `action.check`'s question."""
        project = self.project(params)
        context = project.service.context_for(None)
        refuse(project.service.commands["post"].available(context))
        project.chats.post()
        return None

    async def chat_answer(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """Answer the console's waiting question `question`, by default its first."""
        chats = self.project(params).chats
        yes = flag(params, "yes")
        wanted = params.get("question")
        if wanted is not None and (
            not isinstance(wanted, int) or isinstance(wanted, bool)
        ):
            raise RpcError(INVALID_PARAMS, "question must be a question's id")
        waiting = [q for q in chats.questions if wanted in (None, q.id)]
        if not waiting:
            raise RpcError(REFUSED, "No question is waiting")
        question = waiting[0]
        chats.questions.remove(question)
        if not question.answer.done():
            question.answer.set_result(yes)
        return wire.chat_state(chats)

    async def chat_reply(self, _: Connection, params: Mapping[str, Any]) -> Any:
        """The open chat's last whole reply, empty before the first."""
        chats = self.project(params).chats
        return chats.last_reply if chats.is_open else ""

    async def chat_close(self, _: Connection, params: Mapping[str, Any]) -> Any:
        self.project(params).chats.close()
        return None


NO_CHAT = "No chat is open"


def known_repos(path: Path) -> list[str]:
    repos = read_json(path, PROJECTS_VERSION).get("repos")
    if not isinstance(repos, list):
        return []
    return [repo for repo in repos if isinstance(repo, str) and os.path.isabs(repo)]


def refuse(problem: str | None) -> None:
    if problem is not None:
        raise RpcError(REFUSED, problem or "Refused")


def text(params: Mapping[str, Any], name: str) -> str:
    value = params.get(name)
    if not isinstance(value, str):
        raise RpcError(INVALID_PARAMS, f"{name} must be a string")
    return value


def optional_text(params: Mapping[str, Any], name: str) -> str | None:
    return None if params.get(name) is None else text(params, name)


def flag(params: Mapping[str, Any], name: str) -> bool:
    value = params.get(name, False)
    if not isinstance(value, bool):
        raise RpcError(INVALID_PARAMS, f"{name} must be true or false")
    return value


def count(params: Mapping[str, Any], name: str) -> int:
    value = params.get(name, 0)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RpcError(INVALID_PARAMS, f"{name} must be a whole number, 0 or more")
    return value


def listening_socket(env: Mapping[str, str]) -> tuple[socket.socket, Path | None]:
    """The socket systemd passed (sd_listen_fds(3)), or one bananad binds; with
    the path of one it bound, for it to remove at the end."""
    if activated(env):
        if env.get("LISTEN_FDS") != "1":
            raise OSError("systemd must pass bananad exactly one socket")
        listener = socket.socket(fileno=LISTEN_FDS_START)
        listener.set_inheritable(False)
        if listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM:
            raise OSError("systemd passed a socket that is not a Unix stream socket")
        return listener, None
    path = socket_path(env)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if answers(path):
        raise OSError(f"bananad is already running on {path}")
    # Left by a daemon that did not close: nothing listens on it.
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # Only you may connect: the socket can run anything you can.
    old = os.umask(0o177)
    try:
        listener.bind(str(path))
    finally:
        os.umask(old)
    listener.listen()
    return listener, path


def activated(env: Mapping[str, str]) -> bool:
    return env.get("LISTEN_PID") == str(os.getpid())


def answers(path: Path) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        try:
            probe.connect(str(path))
        except OSError:
            return False
    return True


async def run(daemon: Daemon, listener: socket.socket) -> None:
    """Serve until SIGTERM or SIGINT, then end the open chats cleanly."""
    serving = asyncio.current_task()
    assert serving is not None
    loop = asyncio.get_running_loop()
    for stop in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(stop, serving.cancel)
    # From 3.13 asyncio removes the socket's path on close, unless told not to;
    # `main` removes the path it bound, and systemd keeps the one it passed.
    keep: dict[str, Any] = (
        {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
    )
    server = await asyncio.start_unix_server(
        daemon.connected, sock=listener, limit=LINE_LIMIT, **keep
    )
    try:
        # Front ends are served meanwhile; one opening a project waits its turn.
        await daemon.load_known()
        await server.serve_forever()
    except asyncio.CancelledError:
        log.info("Stopping")
    finally:
        server.close()
        # Before waiting: the server waits for its connections to close.
        await daemon.close()
        await server.wait_closed()


def config_folder(env: Mapping[str, str] = os.environ) -> Path:
    config = env.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config) / "buildbananas"


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    # One line per Linear request would bury the journal.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # Read by the daemon, not passed by systemd: the unit's environment can be
    # read by any process of the user over D-Bus.
    env_file = config_folder() / "env"
    load_dotenv(env_file)
    try:
        listener, bound = listening_socket(os.environ)
    except (OSError, RpcError) as failure:
        sys.exit(f"bananad: {failure}")
    # Taken: the chats and jobs bananad starts must not think systemd passed
    # them a socket.
    for name in LISTEN_ENV:
        os.environ.pop(name, None)
    try:
        asyncio.run(run(Daemon(os.environ, env_file, notify=notify_send), listener))
    finally:
        if bound:
            bound.unlink(missing_ok=True)
