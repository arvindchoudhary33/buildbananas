"""One project: its tasks and its open chat, and what needs both.

That is the `s` step flow, each task's command context, closing a task with its
chat, and the console's view of it all. No Textual, so any front end drives it.
"""

import time

from buildbananas.core.commands import COMMANDS, Context, Step, run_steps
from buildbananas.core.jobs import describe
from buildbananas.core.models import CONSOLE_TAG, Comment, Issue
from buildbananas.services.chat import ChatError
from buildbananas.services.chat_service import ChatService
from buildbananas.services.console import ConsoleActionError, console_tools
from buildbananas.services.jobs import JobControlError
from buildbananas.services.linear import LinearError
from buildbananas.services.tasks import StepError, TaskService
from buildbananas.services.worktree import WorktreeError
from buildbananas.state import job_files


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
            finishing=frozenset(self.tasks.finishing),
        )

    def open_console(self, fresh: bool) -> None:
        repo = self.tasks.repo
        # `C` is refused without a repo, so it is set here.
        assert repo is not None
        tools = console_tools(
            ConsoleHost(self), self.commands, repo, self.tasks.api_key
        )
        self.chats.open_console(tools, fresh)

    async def run(self, issue: Issue) -> tuple[str, str | None]:
        """Take the steps `s` asked about on `issue`.

        Returns what they did, and a warning from starting the agent.
        """
        steps = run_steps(self.context_for(issue))
        identifier = issue.identifier
        chats = self.chats
        final = chats.final if chats.identifier == identifier else None
        warning: str | None = None
        self.tasks.finishing.add(identifier)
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
            self.tasks.finishing.discard(identifier)
        if len(steps) == 1:
            done = f"Started the {issue.stage} agent on {identifier}"
        else:
            done = f"{identifier}: {', '.join(step.done for step in steps)}"
        return done, warning

    async def close_task(self, issue: Issue) -> str:
        done = await self.tasks.close(issue)
        if self.chats.identifier == issue.identifier:
            self.chats.close()
        return done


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

    async def perform(self, command: str, issue: Issue | None, arg: str | None) -> str:
        project, tasks = self.project, self.project.tasks
        try:
            if command == "new_task":
                done = await tasks.create(arg or "")
            elif issue is None:
                raise ConsoleActionError(f"The console needs a task for {command}")
            elif command == "run":
                done, warning = await project.run(issue)
                done = f"{done}. {warning}" if warning else done
            elif command == "cancel":
                done = await tasks.stop(issue.identifier, "stopped from the console")
            elif command == "approve":
                done = await tasks.approve(issue)
            elif command == "reject":
                done = await tasks.reject(issue, f"{CONSOLE_TAG} {arg}")
            elif command == "comment":
                done = await tasks.comment(issue, f"{CONSOLE_TAG} {arg}")
            elif command == "close_task":
                done = await project.close_task(issue)
            else:
                raise ConsoleActionError(f"The console cannot run {command}")
        except (LinearError, JobControlError, WorktreeError, StepError) as error:
            raise ConsoleActionError(str(error)) from error
        self.store.notice(done)
        return done


def stopped_at(steps: tuple[Step, ...], number: int, error: Exception) -> str:
    step = steps[number - 1]
    reason = str(error).rstrip(".")
    text = f"Stopped at step {number} of {len(steps)} ({step.text}): {reason}"
    done = [s.done for s in steps[: number - 1]]
    return f"{text}. Done before it: {', '.join(done)}." if done else text
