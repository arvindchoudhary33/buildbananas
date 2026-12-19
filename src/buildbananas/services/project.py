"""One project: its tasks and its open chat, and what needs both.

That is the `s` step flow, each task's command context, closing a task with its
chat, and the console's view of it all. No Textual, so any front end drives it.
"""

import time

from buildbananas.core.commands import (
    COMMANDS,
    Context,
    Step,
    has_stage_chat,
    run_steps,
)
from buildbananas.core.jobs import describe
from buildbananas.core.models import CONSOLE_TAG, Comment, Issue
from buildbananas.services.chat import ChatError
from buildbananas.services.chat_service import ChatService
from buildbananas.services.console import (
    CLARIFY_REQUEST,
    ConsoleActionError,
    console_tools,
)
from buildbananas.services.jobs import JobControlError
from buildbananas.services.linear import LinearError
from buildbananas.services.tasks import StepError, TaskService
from buildbananas.services.worktree import WorktreeError
from buildbananas.state import job_files

# The commands that act on Linear or a job, which any front end may run.
ACTIONS = ("run", "cancel", "approve", "reject", "comment", "new_task", "close_task")
ACTION_ERRORS = (LinearError, JobControlError, WorktreeError, StepError, ChatError)


class ProjectService:
    def __init__(self, tasks: TaskService, chats: ChatService) -> None:
        self.tasks = tasks
        self.chats = chats
        self.store = tasks.store
        self.commands = {command.id: command for command in COMMANDS}

    def context_for(self, issue: Issue | None) -> Context:
        chats = self.chats
        return Context(
            issue=issue,
            repo=self.tasks.repo,
            workflow=self.tasks.workflow,
            jobs=self.store.busy,
            chat=chats.identifier,
            final_stage=chats.stage if chats.final else None,
            console=chats.console,
            steering=chats.steering,
            finishing=self.store.finishing,
        )

    def open_console(self, fresh: bool, first: str | None = None) -> None:
        repo = self.tasks.repo
        # `C` is refused without a repo, so it is set here.
        assert repo is not None
        tools = console_tools(
            ConsoleHost(self), self.commands, repo, self.tasks.api_key
        )
        self.chats.open_console(tools, fresh, first)

    async def run(self, issue: Issue) -> tuple[str, str | None]:
        """Take the steps `s` asked about on `issue`.

        Returns what they did, and a warning from starting the agent.
        """
        steps = run_steps(self.context_for(issue))
        identifier = issue.identifier
        chats = self.chats
        final = chats.final if chats.identifier == identifier else None
        warning: str | None = None
        self.store.start_finishing(identifier)
        try:
            for number, step in enumerate(steps, 1):
                if len(steps) > 1 and chats.identifier == identifier:
                    chats.note(f"Step {number} of {len(steps)}: {step.text}")
                try:
                    match step.id:
                        case "write":
                            final = await chats.write_final()
                        case "post":
                            assert final is not None
                            await chats.handed_off(identifier, issue.stage, final)
                        case "approve":
                            issue = await self.tasks.approved_gate(identifier)
                        case "close_chat":
                            if chats.identifier == identifier:
                                chats.close()
                        case "start":
                            warning = await self.tasks.start(issue)
                except (
                    StepError,
                    ChatError,
                    JobControlError,
                    LinearError,
                    WorktreeError,
                ) as error:
                    if len(steps) == 1:
                        raise
                    raise StepError(stopped_at(steps, number, error)) from error
        finally:
            self.store.end_finishing(identifier)
        if len(steps) == 1:
            done = f"Started the {issue.stage} agent on {identifier}"
        else:
            done = f"{identifier}: {', '.join(step.done for step in steps)}"
        return done, warning

    async def create_task(self, title: str, description: str = "") -> tuple[str, str]:
        """The new task's identifier, and what was done."""
        identifier = await self.tasks.create(title, description)
        return identifier, f"Created {identifier}: {title}"

    async def close_task(self, issue: Issue) -> str:
        done = await self.tasks.close(issue)
        if self.chats.identifier == issue.identifier:
            self.chats.close()
        return done

    async def perform(
        self,
        command: str,
        issue: Issue | None,
        arg: str | None,
        *,
        console: bool,
        description: str | None = None,
    ) -> str:
        """Run one of `ACTIONS`, once its `available` check passed and its
        `confirm` question was answered; `console` tags what the console wrote.

        `description`: the new task's, for `new_task`.
        """
        tasks = self.tasks
        if command == "new_task":
            _, done = await self.create_task(arg or "", description or "")
            return done
        if issue is None:
            raise StepError(f"{command} needs a task")
        note = f"{CONSOLE_TAG} {arg}" if console else arg or ""
        match command:
            case "run":
                done, warning = await self.run(issue)
                return f"{done}. {warning}" if warning else done
            case "cancel":
                reason = "stopped from the console" if console else "cancelled"
                return await tasks.stop(issue.identifier, reason)
            case "approve":
                return await tasks.approve(issue)
            case "reject":
                return await tasks.reject(issue, note)
            case "comment":
                return await tasks.comment(issue, note)
            case "close_task":
                return await self.close_task(issue)
        raise StepError(f"Not an action: {command}")

    def open_chat(self, issue: Issue) -> str | None:
        """Open the chat on `issue`, or steer its running job; returns why not."""
        if problem := self.commands["chat"].available(self.context_for(issue)):
            return problem
        identifier = issue.identifier
        steering = identifier in self.store.busy
        if not steering and not has_stage_chat(issue):
            return f"{identifier} has no stage chat: ask the console about it"
        if self.chats.identifier == identifier:
            return None
        if problem := self.switch_problem():
            return problem
        self.chats.close()
        self.chats.open_task(issue, steering)
        return None

    def open_console_chat(self, fresh: bool) -> str | None:
        """Open the console, unless it is open and not asked `fresh`; returns why not."""
        if problem := self.commands["console"].available(self.context_for(None)):
            return problem
        if self.chats.console and not fresh:
            return None
        if problem := self.switch_problem():
            return problem
        self.chats.close()
        self.open_console(fresh)
        return None

    def clarify(self, idea: str) -> str | None:
        """Open a fresh console to shape `idea` into a task with the user; returns
        why not."""
        if problem := self.commands["console"].available(self.context_for(None)):
            return problem
        if problem := self.switch_problem():
            return problem
        self.chats.close()
        self.open_console(True, CLARIFY_REQUEST.format(idea=idea.strip()))
        return None

    def switch_problem(self) -> str | None:
        """Why the open chat cannot be closed for another now."""
        if self.chats.busy:
            return (
                f"{self.chats.name.capitalize()} is still answering: stop it, or wait"
            )
        return None


class ConsoleHost:
    """What the console's tools see of the project: the board, and the key actions."""

    def __init__(self, project: ProjectService) -> None:
        self.project = project
        self.store = project.store

    def tasks(self) -> list[Issue]:
        return list(self.store.issues.values())

    def agent(self, identifier: str) -> str | None:
        job = self.store.agent(identifier)
        return describe(job, time.time()) if job else None

    async def comments(self, issue: Issue) -> tuple[Comment, ...]:
        cached = self.store.comments.get(issue.identifier)
        if cached is not None:
            return tuple(cached)
        try:
            return tuple(await self.project.tasks.fetch_comments(issue))
        except LinearError as error:
            raise ConsoleActionError(str(error)) from error

    def job_log(self, identifier: str) -> str | None:
        root = self.project.tasks.jobs_root
        path = job_files.job_folder(root, identifier) / job_files.LOG_FILE
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def context_for(self, issue: Issue | None) -> Context:
        return self.project.context_for(issue)

    async def ask(self, title: str, question: str) -> bool:
        return await self.project.chats.ask(title, question)

    async def perform(
        self,
        command: str,
        issue: Issue | None,
        arg: str | None,
        description: str | None = None,
    ) -> str:
        try:
            done = await self.project.perform(
                command, issue, arg, console=True, description=description
            )
        except ACTION_ERRORS as error:
            raise ConsoleActionError(str(error)) from error
        self.store.notice(done)
        return done


def stopped_at(steps: tuple[Step, ...], number: int, error: Exception) -> str:
    step = steps[number - 1]
    reason = str(error).rstrip(".")
    text = f"Stopped at step {number} of {len(steps)} ({step.text}): {reason}"
    done = [s.done for s in steps[: number - 1]]
    return f"{text}. Done before it: {', '.join(done)}." if done else text
