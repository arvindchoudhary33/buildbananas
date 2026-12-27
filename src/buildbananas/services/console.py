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
from buildbananas.core.models import STAGE_PREFIX, Comment, Issue, split_discussion
from buildbananas.core.workflow import (
    DEFAULT_GATES,
    STAGE_NAMES,
    STATUS_ROLES,
    ConfigError,
    Workflow,
    pipeline_problems,
)
from buildbananas.services.config import CONFIG_FILE, config_path, write_config
from buildbananas.services.guides import (
    GUIDE_ROLES,
    GUIDES_FOLDER,
    GuideError,
    guide_path,
    write_guide,
)
from buildbananas.services.linear import (
    LinearError,
    check_workflow,
    create_project,
    create_stage_labels,
    fetch_team,
    fetch_teams,
    project_exists,
)

SERVER = "console"
TOOL_PREFIX = f"mcp__{SERVER}__"
FILE_TOOLS = ("Read", "Grep", "Glob")
WRITE_GUIDE = "write_guide"
WRITE_CONFIG = "write_config"
CREATE_STAGE_LABELS = "create_stage_labels"
CREATE_PROJECT = "create_project"
# What `:setup` puts in the console's input, for the user to change and send.
SETUP_REQUEST = f"""Set up this project in two steps.
1. Connect Linear. Find the teams with linear_teams and look at a team with linear_team. Ask me which team and project to use; if I want a new project, create it with create_project. Then propose which of the team's statuses each workflow status maps to: {", ".join(f"{role} ({what})" for role, what in STATUS_ROLES.items())}. Also propose the pipeline: which of {", ".join(STAGE_NAMES)} run and which stop for my approval (the default is all three, with my approval after design and verify; a small repo may skip design). Write {CONFIG_FILE} with write_config once I agree. If the team lacks stage labels, offer to create them with create_stage_labels.
2. Write the guides for the designer, builder and verifier. Read the repository first: its layout, docs, config, conventions and tests. Then show me each guide, and write it with write_guide once I agree.
- Designer: the folder structure, where things belong, how the project designs code and APIs, and the conventions a design must follow.
- Builder: how code is written here: patterns, shared utilities to reuse, limits such as file size, naming, comments, and the checks to run before handing off.
- Verifier: exactly which commands check the project (lint, format check, types, tests), how to run them, and what else to check in a change.
- The builder and verifier guides also end with a "How to run it" section, so an agent can run and check the app without rediscovering how: the command that starts it, the services it needs (database, Redis and the like) and how to start them, and the names of the environment variables it reads, never their values. Take them from the README, compose files, scripts and config, not from a guess; leave out what you cannot find.
Keep each one short and specific to this repo, with real paths and commands."""
# The first message of a console opened to shape an idea into a task.
CLARIFY_REQUEST = """I have an idea for a new task. Before creating anything, talk it through with me: ask what you need to know to make it clear, look at the code where it helps, and point out anything that already exists or conflicts with it. When I say so, propose a title and a description (what it is, why it is needed, what done looks like) and create it with new_task.

My idea: {idea}"""
WRITE_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        **{key: {"type": "string"} for key in ("team", "project", *STATUS_ROLES)},
        "stages": {
            "type": "string",
            "description": "The stages that run, in order; omit for all three",
        },
        "gates": {
            "type": "string",
            "description": "The stages that stop for approval; the last must be one",
        },
    },
    "required": ["team", "project", *STATUS_ROLES],
}
LOG_LINES = 60
DENIED = "The user said no. Do not try it again unless they ask."

CONSOLE_BRIEF = """You are the console of a staged workflow on the Linear project "{project}": tasks move through {stages}, with agents doing each stage and the user approving {gates}.
The user asks about the tasks and asks you to act on them. Look with list_tasks, show_task and show_log, and the repository with Read, Grep and Glob. Act with run, stop, approve, reject, comment, new_task and close_task.
Each role has a guide to this project in {guides}/<role>.md ({roles}), which its agent follows. Read them with Read; write one with write_guide when the user asks.
{config} sets the Linear team, project and statuses. Look at Linear with linear_teams and linear_team; write the file with write_config, create a project with create_project, and add missing stage labels with create_stage_labels, when the user asks.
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
        self,
        command: str,
        issue: Issue | None,
        arg: str | None,
        description: str | None = None,
    ) -> str: ...


@dataclass(frozen=True)
class Action:
    """A write tool: the registry command it runs and the input field for its argument.

    `task`: it acts on the task named in its `task` field. `detail`: an optional
    field, passed on as the new task's description.
    """

    command: str
    description: str
    arg: str | None = None
    task: bool = True
    detail: str | None = None


ACTIONS = {
    "run": Action("run", "Run the stage agent on a task"),
    "stop": Action("cancel", "Stop the agent running on a task"),
    "approve": Action("approve", "Approve a task waiting at a gate: moves it to the next stage"),
    "reject": Action("reject", "Send a task waiting at a gate back to its stage, with a note", "note"),
    "comment": Action("comment", "Add a comment to a task", "text"),
    "new_task": Action("new_task", "Create a task at the design stage, assigned to the user, with a markdown description of what it is for and what done looks like", "title", task=False, detail="description"),
    "close_task": Action("close_task", "Close a task: cancels it"),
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
    host: ConsoleHost, commands: Mapping[str, Command], repo: str, api_key: str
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
        fields = [f for f in ("task" if action.task else None, action.arg) if f]
        properties = {f: {"type": "string"} for f in (*fields, action.detail) if f}
        schema = {"type": "object", "properties": properties, "required": fields}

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
                    await host.perform(
                        action.command,
                        issue,
                        _arg(args, action),
                        _detail(args, action),
                    )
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

    async def linear_teams(args: dict[str, Any]) -> ToolResult:
        try:
            teams = await fetch_teams(api_key)
        except LinearError as error:
            return _error(str(error))
        return _text("\n".join(f"{name} ({key})" for name, key in teams) or "No teams.")

    async def linear_team(args: dict[str, Any]) -> ToolResult:
        try:
            team = await fetch_team(api_key, str(args.get("team") or "").strip())
        except LinearError as error:
            return _error(str(error))
        missing = team.missing_stage_labels()
        stage_labels = [
            label for label in team.labels if label.startswith(STAGE_PREFIX)
        ]
        more = " (and more not shown)" if team.more_projects else ""
        parts = [
            f"# {team.name} ({team.key})",
            "Statuses, name: type, in Linear's order\n"
            + "\n".join(f"- {name}: {kind}" for name, kind in team.states.items()),
            "Stage labels: "
            + (", ".join(stage_labels) or "none")
            + (f"; missing: {', '.join(missing)}" if missing else ""),
            "Projects: " + (", ".join(team.projects) or "none") + more,
        ]
        return _text("\n\n".join(parts))

    async def write_config_tool(args: dict[str, Any]) -> ToolResult:
        try:
            path = await asyncio.to_thread(write_config, repo, _chosen(args))
        except ConfigError as error:
            return _error(str(error))
        return _text(
            f"Wrote {path.relative_to(repo)}. Restarting buildbananas puts it to use; "
            "jobs started before then keep the old names. The user commits it."
        )

    async def create_stage_labels_tool(args: dict[str, Any]) -> ToolResult:
        try:
            created = await create_stage_labels(
                api_key, str(args.get("team") or "").strip()
            )
        except LinearError as error:
            return _error(str(error))
        return _text(f"Created {', '.join(created)}." if created else "None missing.")

    async def create_project_tool(args: dict[str, Any]) -> ToolResult:
        team, project = _team_and_project(args)
        try:
            await create_project(api_key, team, project)
        except LinearError as error:
            return _error(str(error))
        return _text(f"Created the project {project} in {team}.")

    reads.extend(
        [
            tool("linear_teams", "List the Linear teams: name and key", {})(
                linear_teams
            ),
            tool(
                "linear_team",
                "Show a Linear team by name: its statuses with their types, its "
                "stage labels and its projects",
                {"team": str},
            )(linear_team),
        ]
    )
    writes = [
        *(write_tool(name, action) for name, action in ACTIONS.items()),
        tool(
            WRITE_CONFIG,
            f"Write {CONFIG_FILE}: the Linear team and project, and the team's "
            "status for each workflow status ("
            + "; ".join(f"{role}: {what}" for role, what in STATUS_ROLES.items())
            + "), and optionally the pipeline: stages and gates, as comma-separated "
            f"names from {', '.join(STAGE_NAMES)}",
            WRITE_CONFIG_SCHEMA,
        )(write_config_tool),
        tool(
            CREATE_STAGE_LABELS,
            "Create the stage labels a Linear team is missing",
            {"team": str},
        )(create_stage_labels_tool),
        tool(
            CREATE_PROJECT,
            "Create a Linear project in a team",
            {"team": str, "project": str},
        )(create_project_tool),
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
        if name == f"{TOOL_PREFIX}{WRITE_CONFIG}":
            return await ask_to_write_config(tool_input)
        if name == f"{TOOL_PREFIX}{CREATE_STAGE_LABELS}":
            return await ask_to_create_stage_labels(tool_input)
        if name == f"{TOOL_PREFIX}{CREATE_PROJECT}":
            return await ask_to_create_project(tool_input)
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
        if detail := _detail(tool_input, action):
            question = f"{question}\n\n{detail}"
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

    async def ask_to_write_config(tool_input: Mapping[str, Any]) -> PermissionResult:
        try:
            chosen = _chosen(tool_input)
            team = await check_workflow(api_key, chosen)
        except (ConfigError, LinearError) as error:
            return PermissionResultDeny(message=f"Not written: {error}")
        exists = await asyncio.to_thread(config_path(repo).exists)
        statuses = ", ".join(
            f"{role} {name}" for role, name in chosen.statuses().items()
        )
        missing = team.missing_stage_labels(chosen.stages)
        parts = [
            f"Write {CONFIG_FILE}? Team {chosen.team}, project {chosen.project}.",
            f"Statuses: {statuses}.",
            "It replaces the one there." if exists else "It is new.",
        ]
        if (chosen.stages, chosen.gates) != (STAGE_NAMES, DEFAULT_GATES):
            parts.append(
                f"Stages: {' → '.join(chosen.stages)}; you approve {', '.join(chosen.gates)}."
            )
        if missing:
            parts.append(f"{team.name} has no {', '.join(missing)} label yet.")
        parts.append("Restart buildbananas to use it.")
        if await host.ask("Write the project config", " ".join(parts)):
            return PermissionResultAllow()
        return PermissionResultDeny(message=DENIED)

    async def ask_to_create_stage_labels(
        tool_input: Mapping[str, Any],
    ) -> PermissionResult:
        try:
            team = await fetch_team(api_key, str(tool_input.get("team") or "").strip())
        except LinearError as error:
            return PermissionResultDeny(message=str(error))
        missing = team.missing_stage_labels()
        if not missing:
            return PermissionResultDeny(message=f"{team.name} has every stage label.")
        question = (
            f"Create the labels {', '.join(missing)} in the Linear team {team.name}?"
        )
        if await host.ask("Create stage labels", question):
            return PermissionResultAllow()
        return PermissionResultDeny(message=DENIED)

    async def ask_to_create_project(tool_input: Mapping[str, Any]) -> PermissionResult:
        team_name, project = _team_and_project(tool_input)
        if not project:
            return PermissionResultDeny(message="The project needs a name.")
        try:
            team = await fetch_team(api_key, team_name)
            if await project_exists(api_key, project):
                return PermissionResultDeny(
                    message=f"A project named {project} already exists: use it."
                )
        except LinearError as error:
            return PermissionResultDeny(message=str(error))
        question = f"Create the Linear project {project} in the team {team.name}?"
        if await host.ask("Create a project", question):
            return PermissionResultAllow()
        return PermissionResultDeny(message=DENIED)

    return ConsoleTools(server, can_use_tool, {t.name: t for t in (*reads, *writes)})


def _chosen(args: Mapping[str, Any]) -> Workflow:
    names = {
        key: str(args.get(key) or "").strip()
        for key in ("team", "project", *STATUS_ROLES)
    }
    if missing := [key for key, name in names.items() if not name]:
        raise ConfigError(f"write_config needs {', '.join(missing)}")
    pipeline = {
        key: tuple(part.strip() for part in str(args[key]).split(",") if part.strip())
        for key in ("stages", "gates")
        if args.get(key)
    }
    if "stages" in pipeline and "gates" not in pipeline:
        raise ConfigError("write_config needs gates when it changes the stages")
    chosen = Workflow(**names, **pipeline)
    if problems := pipeline_problems(chosen.stages, chosen.gates):
        raise ConfigError(f"Pipeline: {problems[0]}")
    return chosen


def _team_and_project(args: Mapping[str, Any]) -> tuple[str, str]:
    return str(args.get("team") or "").strip(), str(args.get("project") or "").strip()


def _role(args: Mapping[str, Any]) -> str:
    return str(args.get("role") or "").strip().lower()


def _arg(args: Mapping[str, Any], action: Action) -> str | None:
    if action.arg is None:
        return None
    return str(args.get(action.arg) or "").strip() or None


def _detail(args: Mapping[str, Any], action: Action) -> str | None:
    if action.detail is None:
        return None
    return str(args.get(action.detail) or "").strip() or None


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


def console_context(
    project: str,
    stages: tuple[str, ...] = STAGE_NAMES,
    gates: tuple[str, ...] = DEFAULT_GATES,
) -> str:
    return CONSOLE_BRIEF.format(
        project=project,
        stages=", ".join(stages),
        gates="each step"
        if gates == stages
        else f"the step after {' and '.join(gates)}",
        guides=GUIDES_FOLDER,
        roles=", ".join(GUIDE_ROLES),
        config=CONFIG_FILE,
    )
