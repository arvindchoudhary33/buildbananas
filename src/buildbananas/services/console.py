"""The console (`C`): one chat across all tasks, with tools that run the key commands.

Reads run freely. A write runs the command's `available` check and asks its
`confirm` question first, so a tool and its key can never disagree. Everything
else Claude tries is refused, such as reading outside the repo.

No Textual import: the app is the `ConsoleHost`.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    SdkMcpTool,
    ToolPermissionContext,
    create_sdk_mcp_server,
    tool,
)
from claude_agent_sdk.types import McpSdkServerConfig, PermissionResult

from buildbananas.core.commands import Command, Context
from buildbananas.core.models import Comment, Issue, split_discussion
from buildbananas.services.guides import (
    GUIDE_ROLES,
    GUIDES_FOLDER,
    GuideError,
    guide_path,
    write_guide,
)

SERVER = "console"
TOOL_PREFIX = f"mcp__{SERVER}__"
FILE_TOOLS = ("Read", "Grep", "Glob")
WRITE_GUIDE = "write_guide"
# What `:setup` puts in the console's input, for the user to change and send.
SETUP_REQUEST = """Set up this project's guides for the designer, builder and verifier. Read the repository first: its layout, docs, config, conventions and tests. Then show me each guide, and write it with write_guide once I agree.
- Designer: the folder structure, where things belong, how the project designs code and APIs, and the conventions a design must follow.
- Builder: how code is written here: patterns, shared utilities to reuse, limits such as file size, naming, comments, and the checks to run before handing off.
- Verifier: exactly which commands check the project (lint, format check, types, tests), how to run them, and what else to check in a change.
Keep each one short and specific to this repo, with real paths and commands."""
LOG_LINES = 60
DENIED = "The user said no. Do not try it again unless they ask."

CONSOLE_BRIEF = """You are the console of a staged workflow on the Linear project "{project}": tasks move through design, build and verify, with agents doing each stage and the user approving each step.
The user asks about the tasks and asks you to act on them. Look with list_tasks, show_task and show_log, and the repository with Read, Grep and Glob. Act with run, stop, approve, reject, comment, new_task and close_task.
Each role has a guide to this project in {guides}/<role>.md ({roles}), which its agent follows. Read them with Read; write one with write_guide when the user asks.
Every action asks the user first. If they say no, accept it. Comments and notes you write are posted as the user's, tagged as written by the console: write them the way the user would want them posted.
Keep replies short, in markdown."""


class ConsoleActionError(Exception):
    pass


class ConsoleHost(Protocol):
    def tasks(self) -> Sequence[Issue]: ...
    def agent(self, identifier: str) -> str | None: ...
    async def comments(self, issue: Issue) -> Sequence[Comment]: ...
    def job_log(self, identifier: str) -> str | None: ...
    def context_for(self, issue: Issue | None) -> Context: ...
    async def ask(self, title: str, question: str) -> bool: ...
    async def perform(
        self, command: str, issue: Issue | None, arg: str | None
    ) -> str: ...


@dataclass(frozen=True)
class Action:
    """A write tool: the registry command it runs and the input field for its argument.

    `task`: it acts on the task named in its `task` field.
    """

    command: str
    description: str
    arg: str | None = None
    task: bool = True


ACTIONS = {
    "run": Action("run", "Run the stage agent on a task"),
    "stop": Action("cancel", "Stop the agent running on a task"),
    "approve": Action("approve", "Approve a task waiting at a gate: moves it to the next stage"),
    "reject": Action("reject", "Send a task waiting at a gate back to its stage, with a note", "note"),
    "comment": Action("comment", "Add a comment to a task", "text"),
    "new_task": Action("new_task", "Create a task at the design stage, assigned to the user", "title", task=False),
    "close_task": Action("close_task", "Close a task: sets it to Canceled"),
}  # fmt: skip


ToolResult = dict[str, Any]
CanUseTool = Callable[
    [str, dict[str, Any], ToolPermissionContext], Awaitable[PermissionResult]
]


@dataclass(frozen=True)
class ConsoleTools:
    server: McpSdkServerConfig
    can_use_tool: CanUseTool
    # By name, as Claude calls them, without the `mcp__console__` prefix.
    tools: Mapping[str, SdkMcpTool[Any]]


def console_tools(
    host: ConsoleHost, commands: Mapping[str, Command], repo: str
) -> ConsoleTools:
    def find(identifier: object) -> Issue | None:
        wanted = str(identifier).strip().upper()
        return next((i for i in host.tasks() if i.identifier.upper() == wanted), None)

    async def list_tasks(args: dict[str, Any]) -> ToolResult:
        lines = []
        for issue in host.tasks():
            agent = host.agent(issue.identifier)
            line = (
                f"{issue.identifier} · {issue.stage} · {issue.status} · {issue.title}"
            )
            lines.append(f"{line} · agent: {agent}" if agent else line)
        return _text("\n".join(lines) or "No tasks on the board.")

    async def show_task(args: dict[str, Any]) -> ToolResult:
        issue = find(args.get("task"))
        if issue is None:
            return _missing(args.get("task"))
        try:
            comments = await host.comments(issue)
        except ConsoleActionError as error:
            return _error(str(error))
        handoff, feedback = split_discussion(comments)
        agent = host.agent(issue.identifier)
        parts = [
            f"# {issue.identifier} {issue.title}",
            f"Stage {issue.stage} · {issue.status}"
            + (f" · blocked by {', '.join(issue.blockers)}" if issue.blockers else "")
            + (f" · agent: {agent}" if agent else ""),
            issue.description or "(no description)",
            f"## Latest handoff\n\n{handoff or '(none)'}",
            "## Comments since the handoff\n\n"
            + ("\n\n".join(f"{c.author}: {c.body}" for c in feedback) or "(none)"),
        ]
        return _text("\n\n".join(parts))

    async def show_log(args: dict[str, Any]) -> ToolResult:
        issue = find(args.get("task"))
        if issue is None:
            return _missing(args.get("task"))
        log = host.job_log(issue.identifier)
        if not log:
            return _text(f"{issue.identifier} has no job log.")
        return _text("\n".join(log.splitlines()[-LOG_LINES:]))

    def write_tool(name: str, action: Action) -> SdkMcpTool[Any]:
        schema: dict[str, type] = {"task": str} if action.task else {}
        if action.arg:
            schema[action.arg] = str

        async def handler(args: dict[str, Any]) -> ToolResult:
            issue = find(args.get("task")) if action.task else None
            if action.task and issue is None:
                return _missing(args.get("task"))
            # Checked again: the board can change while the user answers.
            command = commands[action.command]
            if problem := command.available(host.context_for(issue)):
                return _error(problem)
            try:
                return _text(
                    await host.perform(action.command, issue, _arg(args, action))
                )
            except ConsoleActionError as error:
                return _error(str(error))

        return tool(name, action.description, schema)(handler)

    reads = [
        tool("list_tasks", "List every task: id, stage, status, title and agent", {})(
            list_tasks
        ),
        tool(
            "show_task",
            "Show a task: details, latest handoff and comments",
            {"task": str},
        )(show_task),
        tool("show_log", "Show the end of a task's agent job log", {"task": str})(
            show_log
        ),
    ]

    async def write_guide_tool(args: dict[str, Any]) -> ToolResult:
        role = _role(args)
        try:
            path = await asyncio.to_thread(
                write_guide, repo, role, str(args.get("text") or "")
            )
        except GuideError as error:
            return _error(str(error))
        return _text(
            f"Wrote {path.relative_to(repo)}. The {role} reads it from its next run "
            "on. The user commits it."
        )

    writes = [
        *(write_tool(name, action) for name, action in ACTIONS.items()),
        tool(
            WRITE_GUIDE,
            f"Write a role's guide to this project ({', '.join(GUIDE_ROLES)}), "
            f"replacing {GUIDES_FOLDER}/<role>.md: markdown its agent follows",
            {"role": str, "text": str},
        )(write_guide_tool),
    ]
    server = create_sdk_mcp_server(SERVER, tools=[*reads, *writes])
    read_names = {f"{TOOL_PREFIX}{t.name}" for t in reads}

    async def can_use_tool(
        name: str, tool_input: dict[str, Any], _: ToolPermissionContext
    ) -> PermissionResult:
        if name in read_names:
            return PermissionResultAllow()
        if name in FILE_TOOLS:
            if _inside_repo(name, tool_input, repo):
                return PermissionResultAllow()
            return PermissionResultDeny(
                message="The console only reads inside the repo."
            )
        if name == f"{TOOL_PREFIX}{WRITE_GUIDE}":
            return await ask_to_write_guide(tool_input)
        action = ACTIONS.get(name.removeprefix(TOOL_PREFIX))
        if action is None or not name.startswith(TOOL_PREFIX):
            return PermissionResultDeny(message=f"The console cannot use {name}.")
        issue = find(tool_input.get("task")) if action.task else None
        if action.task and issue is None:
            return PermissionResultDeny(message=_missing_text(tool_input.get("task")))
        arg = _arg(tool_input, action)
        if action.arg and arg is None:
            return PermissionResultDeny(message=f"{name} needs a {action.arg}.")
        command = commands[action.command]
        context = host.context_for(issue)
        if problem := command.available(context):
            return PermissionResultDeny(message=problem)
        assert command.confirm is not None
        question = command.confirm(context, arg)
        if await host.ask(command.description.capitalize(), question):
            return PermissionResultAllow()
        return PermissionResultDeny(message=DENIED)

    async def ask_to_write_guide(tool_input: Mapping[str, Any]) -> PermissionResult:
        role = _role(tool_input)
        if role not in GUIDE_ROLES:
            return PermissionResultDeny(
                message=f"No such role: {role} (one of {', '.join(GUIDE_ROLES)})"
            )
        lines = str(tool_input.get("text") or "").strip().splitlines()
        if not lines:
            return PermissionResultDeny(message="The guide is empty.")
        path = guide_path(repo, role)
        exists = await asyncio.to_thread(path.exists)
        question = (
            f"Write the {role} guide to {GUIDES_FOLDER}/{role}.md "
            f"({len(lines)} lines)? "
            + ("It replaces the one there." if exists else "It is new.")
        )
        if await host.ask("Write a project guide", question):
            return PermissionResultAllow()
        return PermissionResultDeny(message=DENIED)

    return ConsoleTools(server, can_use_tool, {t.name: t for t in (*reads, *writes)})


def _role(args: Mapping[str, Any]) -> str:
    return str(args.get("role") or "").strip().lower()


def _arg(args: Mapping[str, Any], action: Action) -> str | None:
    if action.arg is None:
        return None
    return str(args.get(action.arg) or "").strip() or None


def _inside_repo(name: str, tool_input: Mapping[str, Any], repo: str) -> bool:
    raw = tool_input.get("file_path" if name == "Read" else "path") or repo
    root = Path(repo).resolve()
    path = Path(str(raw)).expanduser()
    path = (path if path.is_absolute() else root / path).resolve()
    return path.is_relative_to(root)


def _text(text: str) -> ToolResult:
    return {"content": [{"type": "text", "text": text}]}


def _error(text: str) -> ToolResult:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _missing_text(identifier: object) -> str:
    return f"No task {identifier} on the board: use list_tasks for the ids."


def _missing(identifier: object) -> ToolResult:
    return _error(_missing_text(identifier))


def console_context(project: str) -> str:
    return CONSOLE_BRIEF.format(
        project=project, guides=GUIDES_FOLDER, roles=", ".join(GUIDE_ROLES)
    )
