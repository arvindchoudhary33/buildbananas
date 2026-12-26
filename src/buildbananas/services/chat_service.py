"""The open chat: a task's chat, the steering of its running job, or the console.

One at a time, held here so it outlives any front end. A front end renders it: it
subscribes to the chat's lines, in the order they happened, and reads its state.
"""

import asyncio
import contextlib
import itertools
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Literal

from buildbananas.core.build_report import tree_of
from buildbananas.core.commands import has_stage_chat
from buildbananas.core.models import (
    OPERATOR_TAG,
    Issue,
    latest_handoff,
    role_of,
)
from buildbananas.services.chat import (
    ChatClosed,
    ChatError,
    ChatEvent,
    DockSession,
    History,
    Notice,
    TextChunk,
    ToolCall,
    TurnEnded,
    final_problem,
    final_prompt,
    open_console,
    open_task_chat,
)
from buildbananas.services.console import ConsoleTools
from buildbananas.services.linear import LinearError, add_comment, finish_stage
from buildbananas.services.steer import JobSteer
from buildbananas.services.tasks import StepError, TaskService
from buildbananas.services.worktree import (
    NoChangesError,
    WorktreeError,
    changes_between,
    ensure_worktree,
    handoff_text,
    worktree_tree,
)
from buildbananas.state.store import Event, JobChanged

State = Literal["closed", "opening", "open", "failed", "ended"]


@dataclass(frozen=True)
class Cleared:
    """A new chat opened: the transcript starts over."""


@dataclass(frozen=True)
class Said:
    """The user's message."""

    text: str


@dataclass(frozen=True)
class Changed:
    """The chat's state changed with no line to show for it."""


@dataclass(frozen=True)
class Unsent:
    """The message could not be sent: give it back to the user."""

    text: str


@dataclass(frozen=True)
class Closed:
    """The chat closed, whoever closed it."""


@dataclass(frozen=True)
class FinalReady:
    """The final the user asked for passed its check, and is ready to post."""


@dataclass(frozen=True)
class QuestionAsked:
    """A console write waits for the user's answer in `questions`."""


Line = (
    ChatEvent | Cleared | Said | Changed | Unsent | Closed | FinalReady | QuestionAsked
)
# Each line comes with the generation of the chat it belongs to.
Listener = Callable[[int, Line], None]


@dataclass(frozen=True)
class Question:
    # Names the question to every front end, so an answer reaches the one it was for.
    id: int
    title: str
    text: str
    answer: asyncio.Future[bool]


class ChatService:
    def __init__(self, tasks: TaskService, chat_budget_usd: float | None) -> None:
        self.tasks = tasks
        self.store = tasks.store
        self.chat_budget_usd = chat_budget_usd
        self.identifier: str | None = None
        self.stage = ""
        # The console: a chat across all tasks, with no task of its own.
        self.console = False
        # Messages go to the agent of the task's running job, not to a chat.
        self.steering = False
        self.state: State = "closed"
        self.session: DockSession | None = None
        # Bumped on every open and close, so lines from a chat that was replaced
        # are dropped.
        self.generation = 0
        self.cost_usd = 0.0
        self.stopping = False
        self.last_reply = ""
        # The running turn was asked for the final.
        self.finalizing = False
        # The checked final reply, ready to post until anything else is sent.
        self.final: str | None = None
        self.questions: deque[Question] = deque()
        self._question_ids = itertools.count(1)
        # What the open chat showed so far, for a front end that joins it later.
        self.transcript: list[Line] = []
        self._reply: list[str] = []
        # The `s` step waiting for the final the running turn writes.
        self._final_waiter: asyncio.Future[str | None] | None = None
        # The open build chat's generation, task and worktree tree when it opened.
        self._opened_tree: tuple[int, str, str] | None = None
        self._listeners: list[Listener] = []
        self.store.subscribe(self._on_store)

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _emit(self, line: Line, generation: int | None = None) -> None:
        if generation in (None, self.generation):
            self._transcribe(line)
        for listener in list(self._listeners):
            listener(self.generation if generation is None else generation, line)

    def _transcribe(self, line: Line) -> None:
        transcript = self.transcript
        if isinstance(line, Cleared | Closed):
            transcript.clear()
        elif isinstance(line, ChatEvent | Said):
            last = transcript[-1] if transcript else None
            if isinstance(line, TextChunk) and isinstance(last, TextChunk):
                transcript[-1] = TextChunk(last.text + line.text)
            else:
                transcript.append(line)

    @property
    def busy(self) -> bool:
        return self.session is not None and self.session.busy

    @property
    def context_tokens(self) -> int:
        return self.session.context_tokens if self.session else 0

    @property
    def is_open(self) -> bool:
        return self.state != "closed"

    @property
    def name(self) -> str:
        return "the console" if self.console else f"the chat on {self.identifier}"

    @property
    def role(self) -> str:
        return role_of(self.stage)

    def status(self) -> str:
        if self.steering and self.state == "open":
            working = self.session is not None and self.session.open
            return "working" if working else "finished"
        if self.state != "open":
            return self.state
        if self.stopping:
            return "stopping"
        return "answering" if self.busy else "ready"

    def problem(self) -> str | None:
        """Why a message cannot be sent now."""
        if self.state == "opening":
            return "The chat is still opening"
        if self.state == "failed":
            return "The chat did not open: close it with q and press c to try again"
        if self.steering and self.session is not None and not self.session.open:
            return f"The {self.role} has finished"
        if self.state == "ended" or self.session is None or not self.session.open:
            return "The chat has ended: close it with q and press c to reopen it"
        return None

    def note(self, text: str) -> None:
        self._emit(Notice(text))

    def open_task(self, issue: Issue, steering: bool) -> None:
        """Open the chat on `issue`, or steer its running job."""
        generation = self._show(issue, steering)
        start = self._start_steering if steering else self._start_chat
        self.tasks.spawn(partial(start, issue, generation), "chat", fatal=False)

    def open_console(
        self, tools: ConsoleTools, fresh: bool, first: str | None = None
    ) -> None:
        """Open the console; `first` is sent as soon as it is open."""
        generation = self._show(None, False)
        self.tasks.spawn(
            partial(self._start_console, tools, generation, fresh, first),
            "chat",
            fatal=False,
        )

    def _show(self, issue: Issue | None, steering: bool) -> int:
        self.generation += 1
        self.identifier = issue.identifier if issue else None
        self.stage = issue.stage if issue else ""
        self.console = issue is None
        self.steering = steering
        self.state = "opening"
        self.session = None
        self.cost_usd = 0.0
        self.stopping = False
        self.last_reply = ""
        self.finalizing = False
        self.final = None
        self._reply = []
        self._emit(Cleared())
        return self.generation

    def close(self) -> None:
        """Close the open chat; its session ends in the background."""
        if not self.is_open:
            return
        self.drop_questions()
        if self._final_waiter and not self._final_waiter.done():
            self._final_waiter.set_result(None)
        opened = self._take_tree()
        session = self.hide()
        if session:
            self.tasks.spawn(
                partial(self._end_session, session, opened), "chat-end", fatal=False
            )
        self._emit(Closed())

    def hide(self) -> DockSession | None:
        """Forget the open chat; returns its session for the caller to close."""
        session = self.session
        self.generation += 1
        self.transcript.clear()
        self.identifier = None
        self.console = False
        self.steering = False
        self.state = "closed"
        self.session = None
        return session

    async def shut_down(self) -> None:
        """Close the chat as the front end goes; nowhere is left to show a failure."""
        opened = self._take_tree()
        session = self.hide()
        if session:
            await session.close()
        if opened:
            # Approve still refuses the edits, so nothing is lost.
            with contextlib.suppress(LinearError, WorktreeError):
                await self.record_chat_edits(*opened)

    def _take_tree(self) -> tuple[str, str] | None:
        """The open build chat's task and starting tree, forgotten once taken."""
        opened, self._opened_tree = self._opened_tree, None
        if opened is None or opened[0] != self.generation:
            return None
        return opened[1], opened[2]

    def _attach(self, generation: int, session: DockSession) -> bool:
        if generation != self.generation:
            return False
        self.session = session
        self.state = "open"
        self.cost_usd = session.cost_usd
        self._emit(Changed())
        return True

    def _failed(self, generation: int, error: str) -> None:
        if generation == self.generation:
            self.state = "failed"
            self._emit(Notice(f"Could not open: {error}"))

    def deliver(self, generation: int, event: ChatEvent) -> None:
        """A session's `on_event`, called from its reader task."""
        if generation != self.generation:
            return
        if isinstance(event, TextChunk):
            self._reply.append(event.text)
        elif isinstance(event, ToolCall):
            if self._reply:
                self._reply.append("\n\n")
        elif isinstance(event, History):
            self._read_history(event)
        elif isinstance(event, TurnEnded):
            reply = self._end_turn(event)
            self._emit(event)
            self._final_ended(reply)
            return
        elif isinstance(event, ChatClosed):
            self.state = "ended"
            self.stopping = False
            self._emit(event)
            self._final_ended(None)
            return
        self._emit(event)

    def _read_history(self, history: History) -> None:
        reply: list[str] = []
        for item in history.items:
            if isinstance(item, str):
                reply = []
            elif isinstance(item, TextChunk):
                reply.append(item.text)
        if reply:
            self.last_reply = "\n\n".join(reply).strip()

    def _end_turn(self, event: TurnEnded) -> str | None:
        """The reply the turn gave, if it ended well."""
        self.stopping = False
        self.cost_usd = event.cost_usd
        reply = "".join(self._reply).strip()
        if reply:
            self.last_reply = reply
        self._reply = []
        return reply if reply and not event.stopped and not event.error else None

    def _final_ended(self, reply: str | None) -> None:
        """The turn that asked for the final ended; None when it fell short."""
        if not self.finalizing:
            return
        self.finalizing = False
        if self._final_waiter and not self._final_waiter.done():
            self._final_waiter.set_result(reply)
            return
        if reply is None:
            return
        missing = final_problem(self.stage, reply)
        if missing:
            self.note(
                f"Not posted: the reply is missing {missing}. "
                "Ask for it, then press Ctrl-s again."
            )
            return
        self.final = reply
        self._emit(FinalReady())

    async def _start_chat(self, issue: Issue, generation: int) -> None:
        repo = self.tasks.repo
        # `c` is refused without a repo, so it is set here.
        assert repo is not None
        job = self.store.jobs.get(issue.identifier)
        try:
            comments = self.store.comments.get(issue.identifier)
            if comments is None:
                comments = tuple(await self.tasks.fetch_comments(issue))
            session = await open_task_chat(
                self.tasks.jobs_root,
                repo,
                issue,
                comments,
                job.state if job else None,
                partial(self.deliver, generation),
                self.chat_budget_usd,
            )
            # Before the chat can edit anything, so closing it knows what it changed.
            if issue.stage == "build":
                worktree = await ensure_worktree(repo, issue.identifier)
                tree = await worktree_tree(worktree.path)
        except (ChatError, WorktreeError, LinearError) as error:
            self._failed(generation, str(error))
            return
        if not self._attach(generation, session):
            await session.close()
            return
        if issue.stage == "build":
            self._opened_tree = (generation, issue.identifier, tree)

    async def _start_steering(self, issue: Issue, generation: int) -> None:
        session = JobSteer(
            self.tasks.jobs_root,
            issue.identifier,
            issue.stage,
            partial(self.deliver, generation),
        )
        if self._attach(generation, session):
            await session.start()
            # A job that ended before the chat attached sends no change to end it.
            await self.end_steering()

    async def _start_console(
        self, tools: ConsoleTools, generation: int, fresh: bool, first: str | None
    ) -> None:
        repo = self.tasks.repo
        # `C` is refused without a repo, so it is set here.
        assert repo is not None
        try:
            session = await open_console(
                self.tasks.jobs_root,
                self.tasks.workflow.project,
                repo,
                tools,
                partial(self.deliver, generation),
                fresh,
                self.chat_budget_usd,
            )
        except ChatError as error:
            self._failed(generation, str(error))
            return
        if not self._attach(generation, session):
            await session.close()
            return
        if first:
            self.send(first)

    def _on_store(self, event: Event) -> None:
        if isinstance(event, JobChanged) and event.identifier == self.identifier:
            self.tasks.spawn(self.end_steering, "chat-steer", fatal=False)

    async def end_steering(self) -> None:
        session = self.session
        if isinstance(session, JobSteer) and self.identifier:
            job = self.store.jobs.get(self.identifier)
            if job is None or not job.active:
                if session.ended:
                    return
                generation = self.generation
                await session.finish(job)
                self._emit(Changed())
                issue = self.store.issues.get(self.identifier)
                if (
                    job is not None
                    and job.status == "done"
                    and issue is not None
                    and has_stage_chat(issue)
                    and generation == self.generation
                ):
                    self.open_task(issue, False)
                    self.note(
                        f"The {session.role} finished: this chat is about its output."
                    )

    async def _end_session(
        self, session: DockSession, opened: tuple[str, str] | None
    ) -> None:
        busy = session.busy
        await session.close()
        if busy:
            self.store.notice(
                "Closed the chat while it was answering: that reply stopped"
            )
        if opened:
            try:
                if await self.record_chat_edits(*opened):
                    self.tasks.reload_comments(self.store.issues[opened[0]])
            except (LinearError, WorktreeError) as error:
                self.store.notice(
                    f"Could not record the chat's edits on {opened[0]}: {error}",
                    "error",
                )

    async def record_chat_edits(self, identifier: str, opened_tree: str) -> bool:
        """Leave a trace on Linear of what a build chat changed and did not hand off."""
        issue = self.store.issues.get(identifier)
        repo = self.tasks.repo
        if issue is None or repo is None:
            return False
        worktree = await ensure_worktree(repo, identifier)
        tree = await worktree_tree(worktree.path)
        if tree == opened_tree:
            return False
        handoff = latest_handoff(await self.tasks.fetch_comments(issue), "builder")
        handed_off = tree_of(handoff) if handoff else None
        if tree == handed_off:
            return False
        changes = "\n".join(await changes_between(worktree.path, handed_off, tree))
        await add_comment(
            self.tasks.api_key,
            issue,
            f"{OPERATOR_TAG} The build chat changed files that are in no handoff "
            f"(tree `{tree}`):\n\n```\n{changes}\n```\n\n"
            "Post them with Ctrl-s in the chat; approve refuses the build until then.",
        )
        return True

    def send(self, text: str) -> str | None:
        """Send the user's message; returns why it cannot be sent, if so."""
        problem = self.problem()
        if problem or self.session is None:
            return problem or ""
        # Anything sent changes what the chat would finalize.
        self._final_ended(None)
        self.final = None
        self._emit(Said(text))
        self.tasks.spawn(
            partial(self._send, self.session, text), "chat-send", fatal=False
        )
        return None

    async def _send(self, session: DockSession, text: str) -> None:
        try:
            await session.send(text)
        except ChatError as error:
            self.store.notice(str(error), "error")
            if self.session is session:
                self._emit(Unsent(text))
            return
        self._emit(Changed())

    def interrupt(self) -> bool:
        """Stop the reply being written; False when none is."""
        session = self.session
        if session is None or not session.busy:
            return False
        self.stopping = True
        self._emit(Changed())
        self.tasks.spawn(partial(self._interrupt, session), "chat-stop", fatal=False)
        return True

    async def _interrupt(self, session: DockSession) -> None:
        try:
            await session.interrupt()
        except ChatError as error:
            self.store.notice(str(error), "error")

    def ask_for_final(self) -> str | None:
        """Ask the chat for its final, checked when it arrives; returns why it
        cannot be asked, if so."""
        problem = self.problem()
        if problem or self.session is None:
            return problem or ""
        if self.busy:
            return "The chat is still answering: wait, or stop it with Ctrl-x"
        self.finalizing = True
        self.final = None
        what = "summary" if self.stage == "build" else self.stage
        self.note(f"Asking for the final {what}…")
        self.tasks.spawn(
            partial(self._send_final_prompt, self.session, final_prompt(self.stage)),
            "chat-send",
            fatal=False,
        )
        return None

    async def _send_final_prompt(self, session: DockSession, prompt: str) -> None:
        try:
            await session.send(prompt)
        except ChatError as error:
            if self.session is session:
                self.finalizing = False
            self.store.notice(str(error), "error")
            return
        self._emit(Changed())

    async def write_final(self) -> str:
        """Ask the open chat for its final version, and check it."""
        problem = self.problem()
        if problem or self.session is None:
            raise StepError(problem or "")
        if self.busy:
            raise StepError(
                "The chat is still answering: wait, or stop it with Ctrl-x, "
                "then press s again"
            )
        session, stage = self.session, self.stage
        waiter: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._final_waiter = waiter
        self.finalizing = True
        self.final = None
        try:
            await session.send(final_prompt(stage))
            self._emit(Changed())
            reply = await waiter
        except ChatError:
            if self.session is session:
                self.finalizing = False
            raise
        finally:
            self._final_waiter = None
        if reply is None:
            raise StepError("The chat stopped before it wrote the final: press s again")
        if missing := final_problem(stage, reply):
            raise StepError(
                f"The reply is missing {missing}: ask the chat for it, "
                "then press s again"
            )
        self.final = reply
        return reply

    def post(self) -> None:
        """Post the checked final as the stage's handoff, in the background."""
        if self.identifier and self.final:
            self.tasks.spawn(
                partial(self._post, self.identifier, self.stage, self.final),
                "post",
                exclusive=True,
                fatal=False,
            )

    async def _post(self, identifier: str, stage: str, final: str) -> None:
        try:
            await self.handed_off(identifier, stage, final)
        except StepError as error:
            self.store.notice(f"{error}. Nothing was posted.", "error")
            return
        except (WorktreeError, LinearError) as error:
            self.store.notice(str(error), "error")
            return
        role = "builder" if stage == "build" else "designer"
        self.store.notice(f"{identifier}: posted the {role} handoff from the chat")

    async def handed_off(self, identifier: str, stage: str, final: str) -> None:
        """Post the chat's final as the stage's handoff, which sets the gate."""
        issue = self.store.issues.get(identifier)
        problem = None
        if issue is None:
            problem = f"{identifier} is no longer on the board"
        elif issue.stage != stage:
            problem = f"{identifier} moved to {issue.stage} since the chat opened"
        elif identifier in self.store.busy:
            problem = f"{identifier} has an agent running"
        if problem or issue is None:
            raise StepError(problem)
        role = "builder" if stage == "build" else "designer"
        text = final
        if role == "builder":
            repo = self.tasks.repo
            assert repo is not None
            worktree = await ensure_worktree(repo, identifier)
            try:
                text = await handoff_text(worktree, final)
            except NoChangesError as error:
                raise StepError(
                    f"{identifier}: the worktree has no uncommitted changes, "
                    "so there is no build to hand off"
                ) from error
        workflow = self.tasks.workflow
        await finish_stage(self.tasks.api_key, workflow, issue, role, text)
        if self.identifier == identifier and self.final == final:
            self.final = None
            self.note(f"Posted as the {role} handoff. {identifier} is {workflow.gate}.")
        self.tasks.reload_comments(issue)
        await self.tasks.load_issues()

    async def ask(self, title: str, question: str) -> bool:
        """A console write waits here for the user's yes, like a key's confirm."""
        answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.questions.append(
            Question(next(self._question_ids), title, question, answer)
        )
        self._emit(QuestionAsked())
        return await answer

    def drop_questions(self) -> None:
        while self.questions:
            answer = self.questions.popleft().answer
            if not answer.done():
                answer.set_result(False)
