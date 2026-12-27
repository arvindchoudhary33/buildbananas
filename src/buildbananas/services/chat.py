"""A multi-turn chat with Claude over the Agent SDK, used by task chat (`c`).

No Textual import: the chat dock renders the events sent to `on_event`.
"""

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    Message,
    ResultMessage,
    SessionMessage,
    ToolUseBlock,
    get_session_messages,
)
from claude_agent_sdk.types import McpSdkServerConfig, StreamEvent, SystemPromptPreset

from buildbananas.core.jobs import HANDOFF_TOKENS, JobState, context_text
from buildbananas.core.models import Comment, Issue, latest_handoff, role_of
from buildbananas.core.stream import BUDGET_SUBTYPE, context_size, tool_summary
from buildbananas.core.workflow import Workflow
from buildbananas.hooks import compaction_settings
from buildbananas.services.console import (
    FILE_TOOLS,
    SERVER,
    TOOL_PREFIX,
    CanUseTool,
    ConsoleTools,
    console_context,
)
from buildbananas.services.guides import read_guide
from buildbananas.services.runner import (
    AGENT_ENV,
    BUILD_ALLOWED,
    BUILD_BUDGET_USD,
    BUILD_TOOLS,
    DESIGN_SECTIONS,
    DESIGN_TOOLS,
    GIT_WRITES,
    LINE_LIMIT,
    MAX_BUDGET_USD,
    guide_section,
)
from buildbananas.services.worktree import COMMIT_LINE, ensure_worktree
from buildbananas.state.chat_files import (
    ChatRecord,
    chat_path,
    console_path,
    forget_record,
    load_record,
    save_record,
)
from buildbananas.state.files import WriteError

ABORTED = ("aborted_streaming", "aborted_tools")
# Claude Code's marker for a stopped turn; also "... for tool use]".
INTERRUPTED = "[Request interrupted by user"
# The model name on replies Claude Code writes itself, such as after a stopped turn.
SYNTHETIC = "<synthetic>"
STOPPED = "Stopped."
CLOSE_GRACE_SECONDS = 10

CHAT_BRIEF = """You are the {role} in a staged workflow. The user wants to talk through the {stage} output of the task below with you: answer their questions and make the changes they ask for. Keep replies short, in markdown. Rewrite the full output only when asked."""

QUESTIONS_BRIEF = """You are the {role} in a staged workflow. The task below has no {stage} output yet, and the user wants to talk it through first. Do not write a {stage} until the user says so. Ask what you need to know to make the problem clear, one or two questions at a time, look at the code where it helps, and point out anything that already exists or conflicts. Once the problem is clear, say so and offer a title and a task description (what it is, why it is needed, what done looks like) for the user to approve. Keep replies short, in markdown."""

BUILD_RULES = """You are in the task's git worktree. Stay inside it. Do not commit, push or switch branches. The user commits."""

CHANGES_SECTION = "Changes from chat"

CHAT_HANDOFF = """This chat's context is nearly full, so it continues in a fresh session. Reply only with a handoff for that session: what the user asked for and decided, what you changed and why, the files involved, what was checked, and what is still open. Do not change any files for this reply."""
CHAT_CONTINUATION = "\n\n# This chat continues from an earlier session that ran out of context. Its handoff\n\n"
HANDED_OFF = (
    "This chat reached {context}, so it continues in a fresh session from a handoff."
)

FINAL_DESIGN = f"""Write the final design now: the full updated design, with these sections:
{"\n".join(f"## {section}" for section in DESIGN_SECTIONS)}
End with a short ## {CHANGES_SECTION} section: what this chat changed in the design, and why.
Reply with the design only."""

FINAL_BUILD = f"""Write the final build summary now: a short summary of what was changed in the worktree and how it was checked.
Then a short ## {CHANGES_SECTION} section: what this chat changed, and why.
Do not change any files for this reply. End with two last lines in this form: each check you ran with ok or fail, then a real commit subject:
CHECKS: ruff check ok; ruff format ok
COMMIT: feat(build): run the build stage in a git worktree"""


class ChatError(Exception):
    pass


@dataclass(frozen=True)
class TextChunk:
    text: str


@dataclass(frozen=True)
class ToolCall:
    name: str
    summary: str | None


@dataclass(frozen=True)
class TurnEnded:
    stopped: bool
    error: str | None
    # This chat's spend, over every time it was opened.
    cost_usd: float


@dataclass(frozen=True)
class Notice:
    text: str


@dataclass(frozen=True)
class ChatClosed:
    """Claude went away without being asked to; the chat has to be reopened."""

    error: str


# A string is one of the user's messages.
HistoryItem = str | TextChunk | ToolCall | Notice


@dataclass(frozen=True)
class History:
    """What a continued chat said before, sent once before anything live."""

    items: tuple[HistoryItem, ...]


ChatEvent = TextChunk | ToolCall | TurnEnded | Notice | ChatClosed | History
OnChatEvent = Callable[[ChatEvent], None]


class Client(Protocol):
    async def connect(self) -> None: ...
    async def query(self, prompt: str) -> None: ...
    def receive_messages(self) -> AsyncIterator[Message]: ...
    async def interrupt(self) -> None: ...
    async def disconnect(self) -> None: ...


ClientFactory = Callable[[ClaudeAgentOptions], Client]


class DockSession(Protocol):
    """What the chat dock talks to: a chat, or a running job it steers."""

    busy: bool

    @property
    def open(self) -> bool: ...

    @property
    def cost_usd(self) -> float: ...

    @property
    def context_tokens(self) -> int: ...

    async def send(self, text: str) -> None: ...

    async def interrupt(self) -> bool: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class ChatSetup:
    cwd: str
    tools: tuple[str, ...]
    allowed: tuple[str, ...]
    budget_usd: float
    denied: tuple[str, ...] = ()
    resume: str | None = None
    fork: bool = False
    # Appended to the system prompt of a chat that starts fresh.
    context: str | None = None
    # What a resumed session's cost total already holds before this chat spends anything.
    baseline_usd: float = 0.0
    # What this chat spent the earlier times it was open.
    spent_usd: float = 0.0
    mcp_servers: Mapping[str, McpSdkServerConfig] | None = None
    # What a fresh session starts with after a handoff, resumed or not.
    fresh_context: str | None = None
    # Asks before the calls no allow rule covers; without it those are denied.
    can_use_tool: CanUseTool | None = None
    # The task a compaction summary is posted on; the console has none.
    identifier: str | None = None


def chat_options(setup: ChatSetup) -> ClaudeAgentOptions:
    system_prompt: SystemPromptPreset = {"type": "preset", "preset": "claude_code"}
    if setup.context:
        system_prompt["append"] = setup.context
    # The same limits as the stage run in `runner._start`.
    return ClaudeAgentOptions(
        tools=list(setup.tools),
        allowed_tools=list(setup.allowed),
        disallowed_tools=list(setup.denied),
        system_prompt=system_prompt,
        strict_mcp_config=True,
        mcp_servers=dict(setup.mcp_servers or {}),
        # `dontAsk` denies without ever calling `can_use_tool`.
        permission_mode="default" if setup.can_use_tool else "dontAsk",
        can_use_tool=setup.can_use_tool,
        resume=setup.resume,
        fork_session=setup.fork,
        max_budget_usd=setup.budget_usd,
        cwd=setup.cwd,
        include_partial_messages=True,
        env=AGENT_ENV,
        settings=compaction_settings(setup.identifier, "chat"),
        extra_args={"restricted": None, "disable-slash-commands": None},
        max_buffer_size=LINE_LIMIT,
    )


class ChatSession:
    """One Claude session that stays open across turns.

    A message sent while a turn runs steers that turn: Claude reads it after the
    current tool call and answers both with one result, so there is no queue.

    Once its context passes `HANDOFF_TOKENS`, the next message first asks for a
    handoff, then goes to a fresh session that starts from it.
    """

    def __init__(
        self,
        setup: ChatSetup,
        on_event: OnChatEvent,
        remember: Callable[[str, float, float], None] | None = None,
        client_factory: ClientFactory = ClaudeSDKClient,
    ) -> None:
        self.setup = setup
        self.on_event = on_event
        self.remember = remember
        self.client_factory = client_factory
        self.busy = False
        self.session_id: str | None = None
        self.total_usd: float | None = None
        self.context_tokens = 0
        self._baseline = setup.baseline_usd
        self._client: Client | None = None
        self._reader: asyncio.Task[None] | None = None
        self._closing = False
        self._lost = False
        # The handoff turn's result, while one runs.
        self._handoff: asyncio.Future[ResultMessage] | None = None
        self._handoff_failed = False
        # Set while the old session is let go for a fresh one.
        self._replacing = False

    @property
    def open(self) -> bool:
        return self._client is not None and not self._closing and not self._lost

    @property
    def cost_usd(self) -> float:
        if self.total_usd is None:
            return self.setup.spent_usd
        return self.setup.spent_usd + max(0.0, self.total_usd - self._baseline)

    async def start(self) -> None:
        client = self.client_factory(chat_options(self.setup))
        try:
            await client.connect()
        except Exception as error:
            raise ChatError(f"Could not start Claude: {error}") from error
        self._client = client
        self._reader = asyncio.create_task(self._read(client))

    async def send(self, text: str) -> None:
        if not self.open or self._client is None:
            raise ChatError("The chat is closed")
        if not text.strip():
            return
        if self._handoff is not None:
            raise ChatError("The chat is moving to a fresh session: send it again then")
        if (
            not self.busy
            and not self._handoff_failed
            and self.context_tokens >= HANDOFF_TOKENS
        ):
            await self._hand_off()
            if self._closing:
                return
        if not self.open or self._client is None:
            raise ChatError("The chat is closed")
        self.busy = True
        try:
            await self._client.query(text)
        except Exception as error:
            self.busy = False
            raise ChatError(f"Could not send: {error}") from error

    async def interrupt(self) -> bool:
        """Stop the running turn; its end arrives as a stopped `TurnEnded`."""
        if not self.busy or not self.open or self._client is None:
            return False
        try:
            await self._client.interrupt()
        except Exception as error:
            raise ChatError(f"Could not interrupt: {error}") from error
        return True

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.busy = False
        if self._handoff is not None and not self._handoff.done():
            self._handoff.set_exception(ChatError("The chat is closed"))
        client, reader = self._client, self._reader
        if client is not None:
            # Disconnecting ends the message stream, so the reader returns on its own.
            with contextlib.suppress(Exception):
                await client.disconnect()
        if reader is not None:
            try:
                async with asyncio.timeout(CLOSE_GRACE_SECONDS):
                    await reader
            except TimeoutError:
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader

    async def _hand_off(self) -> None:
        assert self._client is not None
        self.on_event(
            Notice(HANDED_OFF.format(context=context_text(self.context_tokens)))
        )
        self.busy = True
        self._handoff = asyncio.get_running_loop().create_future()
        try:
            await self._client.query(CHAT_HANDOFF)
            result = await self._handoff
        except Exception as error:
            self._handoff_failed = True
            # A chat that closed or died has already said so.
            if self.open:
                self.on_event(
                    Notice(f"Could not hand off, so this session goes on: {error}")
                )
            return
        finally:
            self._handoff = None
            self.busy = False
        handoff = (result.result or "").strip()
        if _turn_error(result) or result.terminal_reason in ABORTED or not handoff:
            self._handoff_failed = True
            self.on_event(Notice("Could not hand off, so this session goes on."))
            return
        await self._replace(
            replace(
                self.setup,
                resume=None,
                fork=False,
                context=(self.setup.fresh_context or "") + CHAT_CONTINUATION + handoff,
                baseline_usd=0.0,
                spent_usd=self.cost_usd,
            )
        )

    async def _replace(self, setup: ChatSetup) -> None:
        client, reader = self._client, self._reader
        self._replacing = True
        try:
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.disconnect()
            if reader is not None:
                with contextlib.suppress(Exception):
                    await reader
        finally:
            self._replacing = False
        self.setup = setup
        self.session_id = None
        self.total_usd = None
        self.context_tokens = 0
        self._baseline = 0.0
        self._client = self._reader = None
        try:
            await self.start()
        except ChatError as error:
            self._end(str(error))
            raise

    async def _read(self, client: Client) -> None:
        # The SDK re-raises a transport failure as whatever it caught, not only
        # its own error types, so anything that ends the stream closes the chat.
        try:
            async for message in client.receive_messages():
                self._handle(message)
        except Exception as error:
            if not self._closing and not self._replacing:
                self._end(str(error) or type(error).__name__)
        else:
            if not self._closing and not self._replacing:
                self._end("Claude exited")

    def _end(self, error: str) -> None:
        # `close` still has to run, to disconnect what is left of the client.
        self.busy = False
        self._lost = True
        if self._handoff is not None and not self._handoff.done():
            self._handoff.set_exception(ChatError(error))
        self.on_event(ChatClosed(error))

    def _handle(self, message: Message) -> None:
        if self._handoff is not None:
            # The handoff is for the fresh session, not for the transcript.
            if isinstance(message, ResultMessage):
                self._count(message)
                if not self._handoff.done():
                    self._handoff.set_result(message)
            return
        if isinstance(message, StreamEvent):
            text = _text_delta(message.event)
            if text:
                self.busy = True
                self.on_event(TextChunk(text))
        elif isinstance(message, AssistantMessage):
            # Subagent messages carry their parent call; only the chat's own are shown.
            if message.parent_tool_use_id is None:
                self.busy = True
                if message.usage:
                    self.context_tokens = context_size(message.usage)
                for block in message.content:
                    if isinstance(block, ToolUseBlock):
                        self.on_event(
                            ToolCall(_tool_name(block.name), tool_summary(block.input))
                        )
        elif isinstance(message, ResultMessage):
            self._turn_ended(message)

    def _turn_ended(self, message: ResultMessage) -> None:
        self.busy = False
        self._count(message)
        stopped = message.terminal_reason in ABORTED
        self.on_event(
            TurnEnded(stopped, None if stopped else _turn_error(message), self.cost_usd)
        )
        if self.remember and self.session_id and self.total_usd is not None:
            self.remember(self.session_id, self.total_usd, self.cost_usd)

    def _count(self, message: ResultMessage) -> None:
        self.session_id = message.session_id
        total = message.total_cost_usd
        if total is not None:
            if self.total_usd is None and total < self._baseline:
                # The earlier totals were not restored (the session that wrote them
                # did not exit cleanly), so this total is the chat's own.
                self._baseline = 0.0
            # A crash can report zeroed totals; a total never goes down.
            self.total_usd = max(total, self.total_usd or 0.0)


def _tool_name(name: str) -> str:
    return name.removeprefix(TOOL_PREFIX)


def _text_delta(event: dict[str, Any]) -> str | None:
    if event.get("type") != "content_block_delta":
        return None
    delta = event.get("delta") or {}
    if delta.get("type") != "text_delta":
        return None
    text = delta.get("text")
    return text if isinstance(text, str) else None


def _turn_error(message: ResultMessage) -> str | None:
    if message.subtype == BUDGET_SUBTYPE:
        return "the chat budget is used up"
    if message.subtype != "success":
        return "; ".join(message.errors or ()) or message.subtype
    if message.is_error:
        return message.result or message.terminal_reason or "failed"
    return None


@dataclass(frozen=True)
class ChatStart:
    resume: str | None
    fork: bool
    forked_from: str | None
    baseline_usd: float
    spent_usd: float = 0.0


def chat_start(
    record: ChatRecord | None, job: JobState | None, stage: str
) -> ChatStart:
    """Continue the stored chat, fork the stage session, or start fresh.

    The stage session is the last run of this stage that finished. A stored chat
    is continued unless a newer finished run replaced the output it was about.
    """
    stage_session = (
        job.session_id if job and job.stage == stage and job.state == "done" else None
    )
    if record and (stage_session is None or record.forked_from == stage_session):
        return ChatStart(
            record.session_id,
            False,
            record.forked_from,
            record.total_usd,
            record.spent_usd,
        )
    if job and stage_session:
        return ChatStart(stage_session, True, stage_session, job.cost_usd or 0.0)
    return ChatStart(None, False, None, 0.0)


def read_history(
    session_id: str, cwd: str, forked_from: str | None
) -> tuple[HistoryItem, ...]:
    """The chat's earlier messages, from Claude's own transcript of the session.

    A fork keeps the stage session's message ids, so those are left out and only
    what was said in the chat shows. Blocking: it reads the transcript file.
    """
    earlier = (
        {message.uuid for message in get_session_messages(forked_from, cwd)}
        if forked_from
        else set()
    )
    items: list[HistoryItem] = []
    for message in get_session_messages(session_id, cwd):
        if message.uuid in earlier:
            continue
        for item in _history_items(message):
            last = items[-1] if items else None
            if isinstance(item, TextChunk) and isinstance(last, TextChunk):
                items[-1] = TextChunk(f"{last.text}\n\n{item.text}")
            else:
                items.append(item)
    return tuple(items)


def _history_items(message: SessionMessage) -> list[HistoryItem]:
    body = message.message if isinstance(message.message, dict) else {}
    content = body.get("content")
    if message.type == "user":
        if isinstance(content, str):
            return [content] if content.strip() else []
        if not isinstance(content, list):
            return []
        texts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        if any(text.startswith(INTERRUPTED) for text in texts):
            return [Notice(STOPPED)]
        # Tool results come back as user messages with no text.
        return ["\n\n".join(texts)] if texts else []
    if body.get("model") == SYNTHETIC or not isinstance(content, list):
        return []
    items: list[HistoryItem] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and block.get("text"):
            items.append(TextChunk(block["text"]))
        elif block.get("type") == "tool_use":
            name = _tool_name(str(block.get("name", "")))
            items.append(ToolCall(name, tool_summary(block.get("input"))))
    return items


def final_prompt(stage: str) -> str:
    return FINAL_BUILD if stage == "build" else FINAL_DESIGN


def final_problem(stage: str, text: str) -> str | None:
    """What the final reply lacks before it can be the stage's handoff."""
    sections = (
        (CHANGES_SECTION,) if stage == "build" else (*DESIGN_SECTIONS, CHANGES_SECTION)
    )
    missing = [
        f"## {section}"
        for section in sections
        if not re.search(rf"^##\s+{re.escape(section)}\s*$", text, re.M | re.I)
    ]
    if stage == "build" and not COMMIT_LINE.search(text):
        missing.append("the COMMIT: line")
    return ", ".join(missing) or None


def chat_context(
    issue: Issue, comments: Sequence[Comment], guide: str | None = None
) -> str:
    """What a fresh chat knows: the stage's guide, the task, its current output and
    the comments."""
    role = role_of(issue.stage)
    output = latest_handoff(comments, role)
    brief = CHAT_BRIEF if output or role == "builder" else QUESTIONS_BRIEF
    parts = [brief.format(role=role, stage=issue.stage)]
    if role == "builder":
        parts.append(BUILD_RULES)
    if section := guide_section(role, guide).strip():
        parts.append(section)
    parts.append(
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}"
    )
    if role == "builder":
        design = latest_handoff(comments, "designer")
        parts.append(f"# Approved design\n\n{design or '(none)'}")
    parts.append(f"# Current {issue.stage} output\n\n{output or '(none yet)'}")
    discussion = "\n\n".join(f"{c.author}: {c.body}" for c in comments if c.is_feedback)
    parts.append(f"# Comments, oldest first\n\n{discussion or '(none)'}")
    return "\n\n".join(parts)


async def open_task_chat(
    root: Path,
    repo: str,
    issue: Issue,
    comments: Sequence[Comment],
    job: JobState | None,
    on_event: OnChatEvent,
    budget_usd: float | None = None,
    client_factory: ClientFactory = ClaudeSDKClient,
) -> ChatSession:
    """Open the chat on the task's current stage, with that stage's tools and folder."""
    stage = issue.stage
    if stage == "design":
        cwd, tools, allowed, budget = repo, DESIGN_TOOLS, (), MAX_BUDGET_USD
        denied: tuple[str, ...] = ()
    elif stage == "build":
        worktree = await ensure_worktree(repo, issue.identifier)
        cwd, tools, allowed = str(worktree.path), BUILD_TOOLS, BUILD_ALLOWED
        denied = GIT_WRITES
        budget = BUILD_BUDGET_USD
    else:
        raise ChatError(f"{issue.identifier} is at stage {stage}: no chat for it yet")

    guide = await asyncio.to_thread(read_guide, repo, role_of(stage))
    path = chat_path(root, issue.identifier, stage)
    start = chat_start(load_record(path), job, stage)
    setup = ChatSetup(
        cwd=cwd,
        tools=tuple(tools.split(",")),
        allowed=allowed,
        denied=denied,
        budget_usd=budget_usd or float(budget),
        resume=start.resume,
        fork=start.fork,
        context=None if start.resume else chat_context(issue, comments, guide),
        baseline_usd=start.baseline_usd,
        spent_usd=start.spent_usd,
        fresh_context=chat_context(issue, comments, guide),
        identifier=issue.identifier,
    )
    return await _open(root, path, start, setup, on_event, client_factory)


async def open_console(
    root: Path,
    workflow: Workflow,
    repo: str,
    tools: ConsoleTools,
    on_event: OnChatEvent,
    fresh: bool = False,
    budget_usd: float | None = None,
    client_factory: ClientFactory = ClaudeSDKClient,
) -> ChatSession:
    """Open the project's console: its last session, or a new one when `fresh`."""
    project = workflow.project
    path = console_path(root, project)
    if fresh:
        try:
            forget_record(path)
        except WriteError as error:
            raise ChatError(str(error)) from error
    start = chat_start(load_record(path), None, "console")
    setup = ChatSetup(
        cwd=repo,
        tools=FILE_TOOLS,
        allowed=(),
        budget_usd=budget_usd or float(MAX_BUDGET_USD),
        resume=start.resume,
        context=None
        if start.resume
        else console_context(project, workflow.stages, workflow.gates),
        fresh_context=console_context(project, workflow.stages, workflow.gates),
        baseline_usd=start.baseline_usd,
        spent_usd=start.spent_usd,
        mcp_servers={SERVER: tools.server},
        can_use_tool=tools.can_use_tool,
    )
    return await _open(root, path, start, setup, on_event, client_factory)


async def _open(
    root: Path,
    path: Path,
    start: ChatStart,
    setup: ChatSetup,
    on_event: OnChatEvent,
    client_factory: ClientFactory,
) -> ChatSession:
    def remember(session_id: str, total_usd: float, spent_usd: float) -> None:
        record = ChatRecord(session_id, start.forked_from, total_usd, spent_usd)
        try:
            save_record(root, path, record)
        except WriteError as error:
            on_event(Notice(f"This chat will not continue after closing: {error}"))

    if start.resume and not start.fork:
        try:
            items = await asyncio.to_thread(
                read_history, start.resume, setup.cwd, start.forked_from
            )
        except (OSError, ValueError) as error:
            on_event(Notice(f"Could not show the earlier messages: {error}"))
        else:
            if items:
                on_event(History(items))
    session = ChatSession(setup, on_event, remember, client_factory)
    await session.start()
    return session
