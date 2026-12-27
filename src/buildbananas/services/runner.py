import asyncio
import contextlib
import json
import os
import signal
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from buildbananas.core.jobs import HANDOFF_TOKENS, Steer
from buildbananas.core.models import Comment, Issue
from buildbananas.core.stream import Outcome, Progress
from buildbananas.hooks import compaction_settings

# A big tool result arrives as one stream-json line; asyncio's default is 64 KiB.
LINE_LIMIT = 16 * 1024 * 1024
# Stays under the unit's TimeoutStopSec=60, after which systemd kills everything.
INTERRUPT_GRACE_SECONDS = 30
MAX_BUDGET_USD = "40"
BUILD_BUDGET_USD = "40"
DESIGN_TOOLS = "Read,Grep,Glob"
BUILD_TOOLS = "Read,Grep,Glob,Edit,Write,Bash"
# Any command, so the agents can run whatever checks the project has. The user
# commits, so git's writes are denied. Deny rules match a command as it is usually
# written (`git -C . push` slips past), so they keep honest agents on track and are
# no security boundary.
GIT_WRITES = tuple(
    f"Bash(git {command} *)"
    for command in (
        "add", "am", "apply", "branch -d", "branch -D", "branch -m", "branch -M",
        "checkout", "cherry-pick", "clean", "commit", "merge", "mv", "pull", "push",
        "rebase", "reset", "restore", "revert", "rm", "stash", "switch", "tag",
        "update-ref", "worktree",
    )
)  # fmt: skip
BUILD_ALLOWED = ("Edit", "Write", "Bash")
# Bash without Edit or Write: the verifier runs the checks and changes nothing. A
# command that changes files anyway fails the verification (`verification_text`).
VERIFY_TOOLS = "Read,Grep,Glob,Bash"
VERIFY_ALLOWED = ("Bash",)

PROJECT_CHECKS = """Find out how this project checks itself before you run anything: read what it documents in CLAUDE.md, AGENTS.md, README, pyproject.toml, package.json, Makefile or justfile, and its CI config (such as .github/workflows). Run its linters, formatter check, type checker and tests the way it runs them, from the current directory."""

DESIGN_SECTIONS = ("Approach", "Files to change", "Risks", "Open questions")

DESIGN_BRIEF = f"""You are the designer in a staged workflow. A builder will implement your design later, so do not write code.
Read the repository (read-only) and write a design for the task below in markdown with these sections:
{"\n".join(f"## {section}" for section in DESIGN_SECTIONS)}
Be specific: name real files and functions you found. Keep it short. Reply with the design only."""


BUILD_BRIEF = f"""You are the builder in a staged workflow. Implement the approved design below in the current directory, which is a git worktree for this task.
- Stay inside the current directory. Do not touch files outside it.
- Follow the repository's existing conventions and build only what the design asks for.
- Before you finish, run the project's checks and fix what they report. {PROJECT_CHECKS}
- Do not commit, push or switch branches. The user commits.
- If the design is unclear, make the smallest sensible choice and say so in your summary.
Reply with a short summary of what you changed and how you checked it. End with two last lines in this form: each check you ran with ok or fail, then a real commit subject:
CHECKS: ruff check ok; ruff format ok
COMMIT: feat(build): run the build stage in a git worktree"""


VERIFY_BRIEF = f"""You are the verifier in a staged workflow. A builder implemented the approved design below in the current directory, which is a git worktree for this task. Check that change. Do not change anything.
- You cannot edit files. Do not run anything that changes files, such as a formatter or a fixer: any change to the worktree fails the verification.
- Read the change: git status lists every changed and new file, git diff HEAD shows the edits. Read new files in full.
- Check it against the design and the task: everything the design asks for is there, and nothing it does not ask for.
- Run the project's checks, the formatter only in its check mode. {PROJECT_CHECKS}
- Look for bugs, missing error handling, unhandled edge cases and missing tests.
Reply with your findings: what you checked, and each problem with its file and what is wrong, most serious first. Say plainly when you found none. End with two last lines in this form: each check you ran with ok or fail, then pass or fail for the whole change:
CHECKS: ruff check ok; ruff format ok; pytest ok
VERDICT: pass"""


# Compaction is the fallback for a handoff that did not happen. Claude Code compacts
# about 33k under this window, so near 350k.
COMPACT_WINDOW = "383000"
AGENT_ENV = {
    # Otherwise `-p` can wait at exit for background work the agent started.
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW": COMPACT_WINDOW,
}
HANDOFF_NOTE = """Your context is nearly full, so this session ends here and a fresh session continues the task. Stop working now and reply with a handoff for it instead of your final output: what you did, the decisions you made and why, the files you changed, what you checked, what is left, and any messages from the user still to act on."""
CONTINUATION = (
    "\n\n# Your previous session ran out of context. Continue from its handoff\n\n"
)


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
        "\n\n".join(f"{c.author}: {c.body}" for c in comments if not c.is_record)
        or "(none)"
    )


def guide_section(role: str, guide: str | None) -> str:
    """The project's guide for `role`, placed right after the brief; none without one."""
    if not guide:
        return ""
    return (
        f"# This project's guide for the {role}\n\n"
        "The project wrote this for you. Follow it: where it says how to design, "
        "build or check, that is how it is done here.\n\n"
        f"{guide}\n\n"
    )


def _design_section(design: str | None) -> str:
    if design:
        return f"# Approved design\n\n{design}\n\n"
    return (
        "# Approved design\n\nThis project has no design stage: the task above is "
        "the spec. Where this brief says the approved design, read the task.\n\n"
    )


def build_design_prompt(
    issue: Issue, comments: Sequence[Comment], guide: str | None = None
) -> str:
    discussion = _discussion(comments)
    return (
        f"{DESIGN_BRIEF}\n\n"
        f"{guide_section('designer', guide)}"
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}\n\n"
        f"# Earlier comments, oldest first (the latest may be feedback to address)\n\n"
        f"{discussion}"
    )


def build_build_prompt(
    issue: Issue,
    comments: Sequence[Comment],
    design: str | None,
    guide: str | None = None,
) -> str:
    discussion = _discussion(comments)
    return (
        f"{BUILD_BRIEF}\n\n"
        f"{guide_section('builder', guide)}"
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}\n\n"
        f"{_design_section(design)}"
        f"# Comments, oldest first (the latest may be feedback to address)\n\n"
        f"{discussion}"
    )


def build_verify_prompt(
    issue: Issue,
    comments: Sequence[Comment],
    design: str | None,
    build: str,
    guide: str | None = None,
) -> str:
    discussion = _discussion(comments)
    return (
        f"{VERIFY_BRIEF}\n\n"
        f"{guide_section('verifier', guide)}"
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}\n\n"
        f"{_design_section(design)}"
        f"# Approved build: the builder's summary\n\n"
        f"{build}\n\n"
        f"# Comments, oldest first\n\n"
        f"{discussion}"
    )


async def run_design(
    repo: str,
    prompt: str,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
    identifier: str | None = None,
) -> AgentResult:
    settings = compaction_settings(identifier, "designer")
    return await _run(
        repo, prompt, DESIGN_TOOLS, MAX_BUDGET_USD, (), (), settings, on_event, inbox
    )


async def run_build(
    worktree: str,
    prompt: str,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
    identifier: str | None = None,
) -> AgentResult:
    settings = compaction_settings(identifier, "builder")
    return await _run(
        worktree,
        prompt,
        BUILD_TOOLS,
        BUILD_BUDGET_USD,
        BUILD_ALLOWED,
        GIT_WRITES,
        settings,
        on_event,
        inbox,
    )


async def run_verify(
    worktree: str,
    prompt: str,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
    identifier: str | None = None,
) -> AgentResult:
    settings = compaction_settings(identifier, "verifier")
    return await _run(
        worktree,
        prompt,
        VERIFY_TOOLS,
        MAX_BUDGET_USD,
        VERIFY_ALLOWED,
        GIT_WRITES,
        settings,
        on_event,
        inbox,
    )


class Conversation:
    """claude's stdin: the prompt, then the user's messages, until the first result.

    claude reads a message sent mid-turn after the running tool call and answers it
    in the same turn. One that misses the turn is refused: claude may already have
    queued it, so a turn it starts after the result is stopped at once, and that
    result stays the answer. Otherwise it would rewrite its whole output for it.

    Past `HANDOFF_TOKENS` it asks for a handoff instead. When the result answers
    that, the user's messages it missed go to the fresh session instead of being refused.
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
        self.steers: dict[str, Steer] = {}
        self.closed = False
        self.handoff_id: str | None = None
        self.handed_off = False
        # For the fresh session: messages already shown, and messages taken too late to show.
        self.carry: list[Steer] = []
        self.unsent: list[Steer] = []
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

    async def forward(
        self,
        steers: asyncio.Queue[Steer],
        carry: Sequence[Steer] = (),
        unsent: Sequence[Steer] = (),
    ) -> None:
        for steer in carry:
            if not await self._send_steer(steer):
                return
        for steer in unsent:
            if not await self._forward(steer):
                return
        while True:
            steer = await steers.get()
            if not await self._forward(steer):
                return

    async def _forward(self, steer: Steer) -> bool:
        if self.closed:
            self.unsent.append(steer)
            return False
        # Before claude can echo it, so the echo always follows the message.
        self._emit({"type": "steer", "id": steer.id, "text": steer.text})
        return await self._send_steer(steer)

    async def _send_steer(self, steer: Steer) -> bool:
        self.steers[steer.id] = steer
        return await self.send(steer.text + STEER_NOTE, steer.id)

    async def seen(self, event: dict[str, Any]) -> None:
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
        elif (
            kind == "assistant"
            and self.handoff_id is None
            and not self.closed
            and self.progress.context_tokens >= HANDOFF_TOKENS
        ):
            self.handoff_id = str(uuid.uuid4())
            self._emit(
                {"type": "handoff", "context_tokens": self.progress.context_tokens}
            )
            await self.send(HANDOFF_NOTE, self.handoff_id)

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
            self.handed_off = (
                self.handoff_id is not None and self.handoff_id not in self.unanswered
            )
        self.unanswered.discard(self.handoff_id or "")
        self.close()
        if self.handed_off:
            self.carry = [s for i, s in self.steers.items() if i in self.unanswered]
        elif self.unanswered:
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
    denied: tuple[str, ...],
    settings: str,
    on_event: OnEvent | None,
    inbox: Inbox | None = None,
) -> AgentResult:
    """Run the agent, in a fresh session from its handoff each time its context fills."""
    progress = Progress()
    steers: asyncio.Queue[Steer] = asyncio.Queue()
    # One reader for the whole run: the inbox ends when a task iterating it is cancelled.
    pump = asyncio.create_task(_pump(inbox, steers)) if inbox is not None else None
    carry: list[Steer] = []
    unsent: list[Steer] = []
    brief = prompt
    try:
        while True:
            left = float(budget) - (progress.cost_usd or 0.0)
            if left <= 0:
                raise AgentError(f"budget reached (${progress.cost_usd:.2f})")
            text, session = await _session(
                cwd, brief, tools, f"{left:.2f}", allowed, denied, settings, on_event,
                progress,
                steers if pump else None, carry, unsent,
            )  # fmt: skip
            if not session.handed_off:
                return AgentResult(text=text, cost_usd=progress.cost_usd or 0.0)
            carry, unsent = session.carry, session.unsent
            brief = prompt + CONTINUATION + text
            progress.next_round()
            if on_event:
                on_event(progress, {"type": "continue"})
    finally:
        await _stop_forwarding(pump)


async def _pump(inbox: Inbox, steers: asyncio.Queue[Steer]) -> None:
    async for steer in inbox:
        steers.put_nowait(steer)


async def _session(
    cwd: str,
    prompt: str,
    tools: str,
    budget: str,
    allowed: tuple[str, ...],
    denied: tuple[str, ...],
    settings: str,
    on_event: OnEvent | None,
    progress: Progress,
    steers: asyncio.Queue[Steer] | None,
    carry: Sequence[Steer],
    unsent: Sequence[Steer],
) -> tuple[str, Conversation]:
    try:
        process = await _start(cwd, tools, budget, allowed, denied, settings)
    except OSError as error:
        raise AgentError(f"Could not start claude in {cwd}: {error}") from error
    assert process.stderr
    conversation = Conversation(process, progress, on_event)
    stderr = asyncio.create_task(process.stderr.read())
    forward: asyncio.Task[None] | None = None
    try:
        await conversation.send(prompt, str(uuid.uuid4()))
        if steers is not None:
            forward = asyncio.create_task(conversation.forward(steers, carry, unsent))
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
    return outcome.text, conversation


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
            await conversation.seen(event)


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
    cwd: str,
    tools: str,
    budget: str,
    allowed: tuple[str, ...],
    denied: tuple[str, ...],
    settings: str,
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
        *(("--disallowedTools", ",".join(denied)) if denied else ()),
        "--strict-mcp-config",
        # `--restricted` loads no user settings, so these hooks are the only ones.
        "--settings",
        settings,
        "--disable-slash-commands",
        "--permission-mode",
        "dontAsk",
        "--max-budget-usd",
        budget,
        "--output-format",
        "stream-json",
        "--verbose",
        cwd=cwd,
        env={**os.environ, **AGENT_ENV},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=LINE_LIMIT,
    )
