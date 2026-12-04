import asyncio
import contextlib
import json
import os
import signal
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from buildbananas.core.jobs import Steer
from buildbananas.core.models import Comment, Issue
from buildbananas.core.stream import Outcome, Progress

# A big tool result arrives as one stream-json line; asyncio's default is 64 KiB.
LINE_LIMIT = 16 * 1024 * 1024
# Stays under the unit's TimeoutStopSec=60, after which systemd kills everything.
INTERRUPT_GRACE_SECONDS = 30
MAX_BUDGET_USD = "2"
BUILD_BUDGET_USD = "5"
DESIGN_TOOLS = "Read,Grep,Glob"
BUILD_TOOLS = "Read,Grep,Glob,Edit,Write,Bash"
BUILD_ALLOWED = (
    "Edit",
    "Write",
    "Bash(git status *)",
    "Bash(git diff *)",
    "Bash(git log *)",
    "Bash(uvx ruff *)",
)

DESIGN_SECTIONS = ("Approach", "Files to change", "Risks", "Open questions")

DESIGN_BRIEF = f"""You are the designer in a staged workflow. A builder will implement your design later, so do not write code.
Read the repository (read-only) and write a design for the task below in markdown with these sections:
{"\n".join(f"## {section}" for section in DESIGN_SECTIONS)}
Be specific: name real files and functions you found. Keep it short. Reply with the design only."""


BUILD_BRIEF = """You are the builder in a staged workflow. Implement the approved design below in the current directory, which is a git worktree for this task.
- Stay inside the current directory. Do not touch files outside it.
- Follow the repository's existing conventions and build only what the design asks for.
- Before you finish, run the checks you are allowed to run (uvx ruff check ., uvx ruff format --check .) and fix what they report.
- Do not commit, push or switch branches. The user commits.
- If the design is unclear, make the smallest sensible choice and say so in your summary.
Reply with a short summary of what you changed and how you checked it. End with two last lines in this form: each check you ran with ok or fail, then a real commit subject:
CHECKS: ruff check ok; ruff format ok
COMMIT: feat(build): run the build stage in a git worktree"""


# Added to each message the user sends while the agent works, because a message
# that arrives after its last answer starts a new turn whose reply is the result.
STEER_NOTE = """

(The user sent this while you work. Take it into account. Your final reply must still be your complete output, in the form the task asks for.)"""


class AgentError(Exception):
    pass


OnEvent = Callable[[Progress, dict[str, Any]], None]
Inbox = AsyncIterator[Steer]


@dataclass(frozen=True)
class AgentResult:
    text: str
    cost_usd: float


def _discussion(comments: Sequence[Comment]) -> str:
    return (
        "\n\n".join(f"{c.author}: {c.body}" for c in comments if not c.is_operator)
        or "(none)"
    )


def build_design_prompt(issue: Issue, comments: Sequence[Comment]) -> str:
    discussion = _discussion(comments)
    return (
        f"{DESIGN_BRIEF}\n\n"
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}\n\n"
        f"# Earlier comments, oldest first (the latest may be feedback to address)\n\n"
        f"{discussion}"
    )


def build_build_prompt(issue: Issue, comments: Sequence[Comment], design: str) -> str:
    discussion = _discussion(comments)
    return (
        f"{BUILD_BRIEF}\n\n"
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}\n\n"
        f"# Approved design\n\n"
        f"{design}\n\n"
        f"# Comments, oldest first (the latest may be feedback to address)\n\n"
        f"{discussion}"
    )


async def run_design(
    repo: str, prompt: str, on_event: OnEvent | None = None, inbox: Inbox | None = None
) -> AgentResult:
    return await _run(repo, prompt, DESIGN_TOOLS, MAX_BUDGET_USD, (), on_event, inbox)


async def run_build(
    worktree: str,
    prompt: str,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
) -> AgentResult:
    return await _run(
        worktree, prompt, BUILD_TOOLS, BUILD_BUDGET_USD, BUILD_ALLOWED, on_event, inbox
    )


class Conversation:
    """claude's stdin: the prompt, then the user's messages, until the first result.

    claude reads a message sent mid-turn after the running tool call and answers it
    in the same turn. One that misses the turn is refused: claude may already have
    queued it, so a turn it starts after the result is stopped at once, and that
    result stays the answer. Otherwise it would rewrite its whole output for it.
    """

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        progress: Progress,
        on_event: OnEvent | None,
    ) -> None:
        assert process.stdin
        self.process = process
        self.stdin = process.stdin
        self.progress = progress
        self.on_event = on_event
        self.unanswered: set[str] = set()
        self.closed = False
        # The first result, when it succeeded: the run's answer.
        self.final: dict[str, Any] | None = None
        self.stopped = False

    async def send(self, text: str, message_id: str) -> bool:
        if self.closed:
            return False
        message = {
            "type": "user",
            "message": {"role": "user", "content": text},
            "parent_tool_use_id": None,
            "uuid": message_id,
        }
        self.unanswered.add(message_id)
        try:
            self.stdin.write((json.dumps(message) + "\n").encode())
            await self.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            self.close()
            return False
        return True

    async def forward(self, inbox: Inbox) -> None:
        async for steer in inbox:
            if self.closed:
                return
            # Before claude can echo it, so the echo always follows the message.
            self._emit({"type": "steer", "id": steer.id, "text": steer.text})
            if not await self.send(steer.text + STEER_NOTE, steer.id):
                return

    def seen(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "result" and not self.closed:
            self._ended(event)
        elif (
            self.final and not self.stopped and kind in ("init", "replay", "assistant")
        ):
            # A turn after the answer, for a message that missed it.
            self.stopped = True
            with contextlib.suppress(ProcessLookupError):
                self.process.send_signal(signal.SIGINT)

    def answer(self) -> None:
        """Puts back the first result, if a turn after it was stopped."""
        if self.final is not None:
            self.progress.result = self.final

    def _ended(self, result: dict[str, Any]) -> None:
        ids = result.get("answered")
        if isinstance(ids, list):
            self.unanswered.difference_update(ids)
        if result.get("subtype") == "success":
            self.final = self.progress.result
        self.close()
        if self.unanswered:
            self._emit({"type": "late", "ids": sorted(self.unanswered)})

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event:
            self.on_event(self.progress, event)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.stdin.close()


async def _run(
    cwd: str,
    prompt: str,
    tools: str,
    budget: str,
    allowed: tuple[str, ...],
    on_event: OnEvent | None,
    inbox: Inbox | None = None,
) -> AgentResult:
    try:
        process = await _start(cwd, tools, budget, allowed)
    except OSError as error:
        raise AgentError(f"Could not start claude in {cwd}: {error}") from error
    assert process.stderr
    progress = Progress()
    conversation = Conversation(process, progress, on_event)
    stderr = asyncio.create_task(process.stderr.read())
    forward: asyncio.Task[None] | None = None
    try:
        await conversation.send(prompt, str(uuid.uuid4()))
        if inbox is not None:
            forward = asyncio.create_task(conversation.forward(inbox))
        await _read_stream(process, progress, on_event, conversation)
        exit_code = await process.wait()
        errors = (await stderr).decode(errors="replace")
    except asyncio.CancelledError:
        await _stop_forwarding(forward)
        conversation.close()
        await _interrupt(process, progress, on_event)
        stderr.cancel()
        raise
    except BaseException:
        await _stop_forwarding(forward)
        await _kill(process)
        stderr.cancel()
        raise
    await _stop_forwarding(forward)
    conversation.answer()

    outcome = progress.outcome(exit_code, errors)
    if not outcome.ok or outcome.text is None:
        raise AgentError(_failure(outcome))
    return AgentResult(text=outcome.text, cost_usd=outcome.cost_usd or 0.0)


async def _stop_forwarding(forward: asyncio.Task[None] | None) -> None:
    if forward is not None:
        forward.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await forward


async def _read_stream(
    process: asyncio.subprocess.Process,
    progress: Progress,
    on_event: OnEvent | None,
    conversation: Conversation | None = None,
) -> None:
    assert process.stdout
    # Read to EOF: messages can follow the result line.
    while True:
        try:
            line = await process.stdout.readline()
        except ValueError:
            event = {"type": "oversized", "limit": LINE_LIMIT}
        else:
            if not line:
                return
            event = progress.feed(line.decode(errors="replace"))
        if on_event:
            on_event(progress, event)
        if conversation:
            conversation.seen(event)


async def _interrupt(
    process: asyncio.subprocess.Process, progress: Progress, on_event: OnEvent | None
) -> None:
    # SIGTERM ends `claude -p` with no result line; SIGINT ends the turn and still
    # reports the cost, which the caller reads from `progress`.
    try:
        process.send_signal(signal.SIGINT)
        async with asyncio.timeout(INTERRUPT_GRACE_SECONDS):
            await _read_stream(process, progress, on_event)
            await process.wait()
    except (ProcessLookupError, TimeoutError):
        pass
    finally:
        await _kill(process)


async def _kill(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()


def _failure(outcome: Outcome) -> str:
    message = outcome.label.removeprefix("failed: ")
    if outcome.cost_usd is not None:
        message += f" (${outcome.cost_usd:.2f})"
    if outcome.detail:
        message += f": {outcome.detail}"
    return message


async def _start(
    cwd: str, tools: str, budget: str, allowed: tuple[str, ...]
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        "claude",
        "-p",
        "--input-format",
        "stream-json",
        "--replay-user-messages",
        "--restricted",
        "--tools",
        tools,
        *(("--allowedTools", ",".join(allowed)) if allowed else ()),
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-mode",
        "dontAsk",
        "--max-budget-usd",
        budget,
        "--output-format",
        "stream-json",
        "--verbose",
        cwd=cwd,
        # Otherwise `-p` can wait at exit for background work the agent started.
        env={**os.environ, "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=LINE_LIMIT,
    )
