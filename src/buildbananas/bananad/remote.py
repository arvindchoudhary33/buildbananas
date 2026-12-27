"""A project bananad holds, mirrored for a front end that shows it live.

The store is a copy that bananad's events keep: issues, jobs, comments, sync, and
the selected task's log. The selection and filter stay this front end's own. Every
act is a call, which bananad checks again, so a stale copy can only be refused.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from buildbananas.bananad import wire
from buildbananas.bananad.client import NOT_RUNNING, BananadError, Client, Disconnected
from buildbananas.bananad.protocol import METHOD_NOT_FOUND
from buildbananas.core.commands import COMMANDS, Context
from buildbananas.core.models import Comment, Issue, role_of
from buildbananas.core.workflow import Workflow
from buildbananas.services.chat import Notice
from buildbananas.services.chat_service import Cleared, Closed, Line, Listener, Unsent
from buildbananas.services.tasks import Spawn
from buildbananas.state.store import Severity, Store

Json = dict[str, Any]
Connect = Callable[[], Awaitable[Client]]
GONE = "bananad closed the connection: restart buildbananas to reconnect"
OLDER = (
    "bananad is older than this buildbananas: run "
    "`systemctl --user restart bananad` and restart buildbananas"
)
UNREADABLE = (
    "bananad sent what this buildbananas cannot read ({error}): after an upgrade, "
    "run `systemctl --user restart bananad` and restart buildbananas"
)
# Followers of the list of every project, rather than of one project.
PROJECTS = "projects"
# What reading JSON another version of bananad sent can raise.
UNREADABLE_ERRORS = (wire.WireError, LookupError, TypeError)


@dataclass(frozen=True)
class Done:
    """What an action did, a warning to show, and the task it was on or made."""

    text: str
    warning: str | None
    task: str | None


class RemoteError(Exception):
    """A call bananad refused or could not answer; the message is for the user."""


class RemoteChat:
    """The project's one open chat, as bananad last said it is."""

    def __init__(self, project: "RemoteProject") -> None:
        self.project = project
        # The chat's state as bananad last sent it.
        self.data: Json = wire_chat_closed()
        # Answered here: bananad's state may still list them until it hears.
        self.answered: set[int] = set()
        # Asked bananad for a chat it has not said is open yet: the dock shows it
        # opening meanwhile, as one that closes for it is replaced, not gone.
        self.opening = False
        self._listeners: list[Listener] = []

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def heard(self, data: Json, line: Line | None = None) -> None:
        self.data = data
        if data["open"]:
            self.opening = False
        if line is not None:
            self._emit(line)

    def _emit(self, line: Line) -> None:
        for listener in list(self._listeners):
            listener(self.generation, line)

    def replay(self, transcript: list[Json]) -> None:
        """Show the open chat from its start, as a front end that just joined."""
        self._emit(Cleared())
        for line in transcript:
            self._emit(wire.line_from(line))

    @property
    def questions(self) -> list[Json]:
        """The console's questions still waiting, first asked first."""
        return [q for q in self.data["questions"] if q["id"] not in self.answered]

    @property
    def state(self) -> str:
        return "opening" if self.opening else self.data["state"]

    @property
    def generation(self) -> int:
        return self.data["generation"]

    @property
    def identifier(self) -> str | None:
        return self.data["identifier"]

    @property
    def stage(self) -> str:
        return self.data["stage"]

    @property
    def role(self) -> str:
        return role_of(self.stage)

    @property
    def console(self) -> bool:
        return self.data["console"]

    @property
    def steering(self) -> bool:
        return self.data["steering"]

    @property
    def is_open(self) -> bool:
        return self.opening or self.data["open"]

    @property
    def busy(self) -> bool:
        return self.data["busy"]

    @property
    def final_ready(self) -> bool:
        return self.data["final_ready"]

    @property
    def cost_usd(self) -> float:
        return self.data["cost_usd"]

    @property
    def context_tokens(self) -> int:
        return self.data["context_tokens"]

    @property
    def name(self) -> str:
        return "the console" if self.console else f"the chat on {self.identifier}"

    def status(self) -> str:
        return "opening" if self.opening else self.data["status"]

    def ask_to_open(self, method: str, **params: Any) -> None:
        self.opening = True
        self.project.call_later("chat-open", method, failed=self.not_opened, **params)

    def not_opened(self) -> None:
        self.opening = False
        self._emit(Closed())

    def note(self, text: str) -> None:
        """Shown in this front end's chat only."""
        self._emit(Notice(text))

    def send(self, text: str) -> str | None:
        """Send `text`; returns why it cannot be sent now. bananad echoes it to
        every front end once sent, and a refusal gives it back here."""
        if self.opening:
            return "The chat is still opening"
        if problem := self.data["problem"]:
            return problem
        self.project.call_later(
            "chat-send", "chat.send", text=text, failed=lambda: self._emit(Unsent(text))
        )
        return None

    def interrupt(self) -> bool:
        """Stop the reply being written; False when none is."""
        if not self.busy:
            return False
        self.project.call_later("chat-interrupt", "chat.interrupt")
        return True

    def ask_for_final(self) -> None:
        self.project.call_later("chat-final", "chat.final")

    def post(self) -> None:
        self.project.call_later("chat-post", "chat.post")

    def answer(self, question: int, yes: bool) -> None:
        self.answered.add(question)
        self.project.call_later(
            "chat-answer", "chat.answer", question=question, yes=yes
        )

    def close(self) -> None:
        if self.is_open:
            self.project.call_later("chat-close", "chat.close")


def wire_chat_closed() -> Json:
    return {
        "open": False,
        "generation": 0,
        "identifier": None,
        "stage": "",
        "role": "",
        "console": False,
        "steering": False,
        "state": "closed",
        "status": "closed",
        "busy": False,
        "problem": None,
        "cost_usd": 0.0,
        "context_tokens": 0,
        "final_ready": False,
        "questions": [],
    }


class Session:
    """The front end's one connection to bananad; each project it shows follows
    its own events over it."""

    def __init__(self, connect: Connect) -> None:
        self.connect = connect
        self.client: Client | None = None
        self._followers: dict[str, Callable[[Json], None]] = {}
        self._connecting = asyncio.Lock()

    async def start(self) -> Client:
        """Connect, once; raises `RemoteError` if bananad cannot be reached."""
        async with self._connecting:
            if self.client is None:
                try:
                    client = await self.connect()
                except OSError as error:
                    raise RemoteError(NOT_RUNNING) from error
                # Each event lands before any reply read after it, so an answer
                # finds the store already as bananad left it.
                client.on_event = self.received
                self.client = client
        return self.client

    def follow(self, key: str, listener: Callable[[Json], None]) -> Callable[[], None]:
        self._followers[key] = listener
        return lambda: self.unfollow(key, listener)

    def unfollow(self, key: str, listener: Callable[[Json], None]) -> None:
        if self._followers.get(key) is listener:
            del self._followers[key]

    def received(self, event: Json) -> None:
        key = PROJECTS if event.get("type") == PROJECTS else event.get("project")
        listener = self._followers.get(key)
        if listener is not None:
            listener(event)

    async def call(self, method: str, **params: Any) -> Any:
        """Raises `RemoteError` with bananad's reason, or that it went away."""
        if self.client is None:
            raise RemoteError(NOT_RUNNING)
        try:
            return await self.client.call(method, **params)
        except BananadError as error:
            if error.code == METHOD_NOT_FOUND:
                raise RemoteError(OLDER) from error
            raise RemoteError(error.message) from error
        except (Disconnected, ConnectionError) as error:
            raise RemoteError(GONE) from error

    async def close(self) -> None:
        if self.client is not None:
            with contextlib.suppress(ConnectionError):
                await self.client.close()


class RemoteProject:
    """One project in bananad, followed from `open` until `close`."""

    def __init__(self, path: str, session: Session, spawn: Spawn) -> None:
        self.path = path
        self.session = session
        self.spawn = spawn
        # bananad says the project's workflow once it is open.
        self.store = Store(Workflow())
        self.chats = RemoteChat(self)
        self.commands = {command.id: command for command in COMMANDS}
        self.client: Client | None = None
        self.key: str | None = None
        # False: the repo has no config.toml, so it shows no tasks.
        self.linked = True
        # Where the selected task's log was read up to: task, job run, offset.
        self.log_read: tuple[str, float, int] | None = None
        # Events that came before the snapshot they follow was loaded.
        self._early: list[Json] | None = []
        self._unfollow: Callable[[], None] | None = None
        # Lives as long as the connection, not as any front end's work.
        self._listening: asyncio.Task[None] | None = None

    @property
    def repo(self) -> str | None:
        return self.key

    @property
    def workflow(self) -> Workflow:
        return self.store.workflow

    async def open(self) -> None:
        """Connect and open the project; raises `RemoteError` if bananad cannot."""
        self.client = await self.session.start()
        opened = await self.call("project.open", path=self.path)
        try:
            self.key = opened["project"]
            self.store.workflow = wire.workflow_from(opened["workflow"])
        except UNREADABLE_ERRORS as error:
            raise RemoteError(UNREADABLE.format(error=error)) from error

    async def follow(self) -> None:
        """Take the project as it is now, then every change bananad tells."""
        client = self.client
        assert client is not None and self.key is not None
        # Joined first: the reader may take the events after the snapshot before
        # this goes on, and holds them until the snapshot is in.
        self._unfollow = self.session.follow(self.key, self.received)
        snapshot = await self.call("subscribe")
        try:
            self.load(snapshot)
        except UNREADABLE_ERRORS as error:
            raise RemoteError(UNREADABLE.format(error=error)) from error
        early, self._early = self._early or [], None
        for event in early:
            self.received(event)
        self._listening = asyncio.create_task(self.watch(client))

    def load(self, snapshot: Json) -> None:
        store = self.store
        self.linked = snapshot["linked"]
        store.workflow = wire.workflow_from(snapshot["workflow"])
        sync = wire.sync_from(snapshot["sync"])
        store.set_jobs({i: wire.job_from(job) for i, job in snapshot["jobs"].items()})
        store.set_issues(
            [wire.issue_from(issue) for issue in snapshot["issues"]],
            sync.source,
            sync.fetched_at or 0.0,
        )
        store.set_sync(sync)
        store.set_finishing(frozenset(snapshot["finishing"]))
        self.chats.heard(snapshot["chat"])
        self.chats.replay(snapshot["transcript"])

    async def watch(self, client: Client) -> None:
        await client.ended.wait()
        self.store.notice(GONE, "error")

    def received(self, event: Json) -> None:
        """Called from the client's reader, which must not fail on one event."""
        if self._early is not None:
            self._early.append(event)
            return
        try:
            self.heard(event)
        except UNREADABLE_ERRORS as error:
            self.store.notice(UNREADABLE.format(error=error), "error")

    def heard(self, event: Json) -> None:
        if event.get("project") != self.key:
            return
        store = self.store
        match event["type"]:
            case "issues":
                issues = {
                    i: issue
                    for i, issue in store.issues.items()
                    if i not in event["removed"]
                }
                for data in event["changed"]:
                    issue = wire.issue_from(data)
                    issues[issue.identifier] = issue
                sync = store.sync
                store.set_issues(issues.values(), sync.source, sync.fetched_at or 0.0)
            case "job":
                jobs = dict(store.jobs)
                if event["job"] is None:
                    jobs.pop(event["identifier"], None)
                else:
                    jobs[event["identifier"]] = wire.job_from(event["job"])
                store.set_jobs(jobs)
            case "comments":
                store.set_comments(
                    event["identifier"],
                    [wire.comment_from(c) for c in event["comments"]],
                )
            case "comments_failed":
                if event["identifier"] not in store.comments:
                    store.comments_failed(event["identifier"], event["error"])
            case "notice":
                store.notice(event["text"], event["severity"])
            case "job_ended":
                store.job_ended(wire.job_from(event["job"]))
            case "task_created":
                store.task_created(event["identifier"])
            case "sync":
                store.set_sync(wire.sync_from(event))
            case "finishing":
                store.set_finishing(frozenset(event["tasks"]))
            case "chat":
                self.chats.heard(event["chat"], wire.line_from(event["line"]))

    async def call(self, method: str, **params: Any) -> Any:
        """Raises `RemoteError` with bananad's reason, or that it went away."""
        if self.key is not None:
            params = {"project": self.key, **params}
        return await self.session.call(method, **params)

    def call_later(
        self,
        group: str,
        method: str,
        *,
        failed: Callable[[], None] | None = None,
        severity: Severity = "warning",
        **params: Any,
    ) -> None:
        """Call in the background; a refusal is told as a notice."""

        async def work() -> None:
            try:
                await self.call(method, **params)
            except RemoteError as error:
                self.store.notice(str(error), severity)
                if failed:
                    failed()

        self.spawn(work, group, fatal=False)

    def context_for(self, issue: Issue | None) -> Context:
        chats = self.chats
        return Context(
            issue=issue,
            repo=self.repo,
            workflow=self.workflow,
            jobs=self.store.busy,
            chat=chats.identifier,
            final_stage=chats.stage if chats.final_ready else None,
            console=chats.console,
            steering=chats.steering,
            finishing=self.store.finishing,
        )

    def refresh(self) -> None:
        self.call_later("refresh", "project.refresh", severity="error")

    def reload_comments(self, issue: Issue, group: str | None = None) -> None:
        """In the background; the selected task shares one group, so moving on
        cancels the last fetch."""
        self.spawn(
            partial(self.load_discussion, issue),
            group or f"comments-{issue.identifier}",
            exclusive=True,
            fatal=False,
        )

    async def load_discussion(self, issue: Issue) -> None:
        """What bananad holds first, as its cache may: then fresh from Linear."""
        identifier = issue.identifier
        try:
            if identifier not in self.store.comments:
                held = await self.call("task.comments", task=identifier, cached=True)
                if held is not None:
                    self.store.prime_comments(
                        identifier, [wire.comment_from(c) for c in held]
                    )
            await self.fetch_comments(issue)
        except RemoteError as error:
            if identifier in self.store.comments:
                self.store.notice(
                    f"{identifier}: could not refresh comments: {error}", "warning"
                )
            else:
                self.store.comments_failed(identifier, str(error))

    async def fetch_comments(self, issue: Issue) -> list[Comment]:
        """Fresh from Linear; the store takes them too."""
        data = await self.call("task.comments", task=issue.identifier, fresh=True)
        comments = [wire.comment_from(c) for c in data]
        self.store.set_comments(issue.identifier, comments)
        return comments

    async def follow_log(self) -> None:
        """Read what the selected task's job wrote since the last read."""
        store = self.store
        issue = store.selected_issue
        job = store.jobs.get(issue.identifier) if issue else None
        if issue is None or job is None:
            return
        identifier, started_at = issue.identifier, job.state.started_at
        read = self.log_read
        offset = read[2] if read and read[:2] == (identifier, started_at) else 0
        try:
            log = await self.call(
                "task.log", task=identifier, started_at=started_at, offset=offset
            )
        except RemoteError:
            return
        if log is None or store.selected != identifier:
            return
        self.log_read = (identifier, log["started_at"], log["offset"])
        store.add_log(
            identifier, log["started_at"], log["events"], restart=log["restart"]
        )

    async def perform(self, command: str, issue: Issue | None, arg: str | None) -> Done:
        """Run one of bananad's actions once its question was answered here."""
        params: Json = {"command": command}
        if issue is not None:
            params["task"] = issue.identifier
        if arg is not None:
            params["arg"] = arg
        done = await self.call("action.run", **params)
        return Done(done["done"], done["warning"], done["task"])

    async def last_reply(self) -> str:
        return await self.call("chat.reply")

    def open_chat(self, issue: Issue) -> None:
        self.chats.ask_to_open("chat.open", task=issue.identifier)

    def open_console(self, fresh: bool) -> None:
        self.chats.ask_to_open("chat.console", fresh=fresh)

    async def close(self) -> None:
        """Stop following; the session's connection stays for other projects."""
        if self._unfollow is not None:
            self._unfollow()
            # bananad lets a project no front end follows be forgotten.
            with contextlib.suppress(RemoteError):
                await self.call("unsubscribe")
        if self._listening is not None:
            self._listening.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listening
