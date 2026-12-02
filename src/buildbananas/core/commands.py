"""Every user action, defined once: keys, `:` names, help and later the chat's tools.

Front ends bind their own handlers by command id.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from buildbananas.core.models import STAGES, WORKING_STATUS, Issue, gate_problem

GLOBAL = "global"
BOARD = "board"
DETAIL = "detail"
PANES = (BOARD, DETAIL)

MOVE = "move"
WINDOWS = "panes"
TASK = "task"
APP = "app"


@dataclass(frozen=True)
class Context:
    issue: Issue | None = None
    repo: str | None = None
    jobs: Mapping[str, str] = field(default_factory=dict)


def _always(_: Context) -> str | None:
    return None


@dataclass(frozen=True)
class Command:
    """`confirm` writes the question asked before a write.

    For a command with an `arg` that was not given, the question comes with a box
    for it, and entering the argument counts as the answer.
    """

    id: str
    group: str
    scopes: tuple[str, ...]
    keys: tuple[str, ...]
    description: str
    names: tuple[str, ...] = ()
    arg: str | None = None
    available: Callable[[Context], str | None] = _always
    confirm: Callable[[Context, str | None], str] | None = None


class CommandLineError(ValueError):
    pass


def _can_run(ctx: Context) -> str | None:
    issue = ctx.issue
    if not issue:
        return "No task selected"
    if issue.identifier in ctx.jobs:
        return f"{issue.identifier} already has an agent ({ctx.jobs[issue.identifier]})"
    if not ctx.repo or not os.path.isdir(ctx.repo):
        return "Set BUILDBANANAS_REPO in .env to the project folder the agents should work in"
    if issue.stage not in ("design", "build"):
        return "Only the design and build stages can run so far"
    if issue.status not in ("Todo", WORKING_STATUS):
        return f"{issue.identifier} is {issue.status}: approve or reject it first"
    return None


def _can_cancel(ctx: Context) -> str | None:
    issue = ctx.issue
    if not issue:
        return "No task selected"
    if issue.identifier not in ctx.jobs:
        return f"{issue.identifier} has no agent running"
    return None


def _at_gate(ctx: Context) -> str | None:
    return gate_problem(ctx.issue) if ctx.issue else "No task selected"


def _can_approve(ctx: Context) -> str | None:
    problem = _at_gate(ctx)
    if problem or not ctx.issue:
        return problem
    last = STAGES[-1]
    if ctx.issue.stage == last:
        return f"{last.capitalize()} is the last stage. Marking Done is up to you."
    return None


def _confirm_run(ctx: Context, _: str | None) -> str:
    issue = _selected(ctx)
    role = "builder" if issue.stage == "build" else "designer"
    question = f"Run the {role} on {issue.identifier}? Sets {WORKING_STATUS}."
    # Warn, never refuse: Linear relations are often stale.
    if issue.blockers:
        return f"Blocked by {', '.join(issue.blockers)}. {question}"
    return question


def _confirm_cancel(ctx: Context, _: str | None) -> str:
    issue = _selected(ctx)
    return f"Stop the agent on {issue.identifier}? Its Linear status stays as it is."


def _confirm_approve(ctx: Context, _: str | None) -> str:
    issue = _selected(ctx)
    next_stage = STAGES[STAGES.index(issue.stage) + 1]
    return (
        f"Approve {issue.identifier}: {issue.stage} → {next_stage}, "
        f"status {WORKING_STATUS}?"
    )


def _confirm_reject(ctx: Context, note: str | None) -> str:
    issue = _selected(ctx)
    start = f"Send {issue.identifier} back to {issue.stage}"
    return f"{start} with this note:" if note is None else f'{start} with "{note}"?'


def _selected(ctx: Context) -> Issue:
    # Questions are only written after `available` passed, which needs a task.
    assert ctx.issue is not None
    return ctx.issue


COMMANDS = (
    Command("down", MOVE, PANES, ("j", "<Down>"), "down"),
    Command("up", MOVE, PANES, ("k", "<Up>"), "up"),
    Command("top", MOVE, PANES, ("gg",), "top, or line [count]"),
    Command("bottom", MOVE, PANES, ("G",), "bottom, or line [count]"),
    Command("half_page_down", MOVE, PANES, ("<C-d>",), "half page down"),
    Command("half_page_up", MOVE, PANES, ("<C-u>",), "half page up"),
    Command("prev_group", MOVE, (BOARD,), ("{",), "previous stage"),
    Command("next_group", MOVE, (BOARD,), ("}",), "next stage"),
    Command("open", MOVE, (BOARD,), ("l", "<CR>"), "open task, or fold"),
    Command("fold", MOVE, (BOARD,), ("za",), "fold the stage"),
    Command("back", MOVE, (DETAIL,), ("h",), "back to board"),
    Command("prev_tab", MOVE, (GLOBAL,), ("H", "gT"), "previous detail tab"),
    Command("next_tab", MOVE, (GLOBAL,), ("L", "gt"), "next detail tab"),
    Command("focus_board", WINDOWS, (GLOBAL,), ("<C-w>h", "<Space>wh"), "board pane"),
    Command("focus_detail", WINDOWS, (GLOBAL,), ("<C-w>l", "<Space>wl"), "detail pane"),
    Command("next_pane", WINDOWS, (GLOBAL,), ("<Tab>",), "next pane"),
    Command("prev_pane", WINDOWS, (GLOBAL,), ("<S-Tab>",), "previous pane"),
    Command(
        "zoom", WINDOWS, (GLOBAL,), ("<C-w>o", "<Space>wo"), "zoom pane", ("zoom",)
    ),
    Command("escape", WINDOWS, (GLOBAL,), ("<Esc>",), "unzoom, or back to board"),
    Command(
        "run",
        TASK,
        (GLOBAL,),
        ("s",),
        "run stage agent",
        ("run",),
        available=_can_run,
        confirm=_confirm_run,
    ),
    Command(
        "cancel",
        TASK,
        (GLOBAL,),
        ("X",),
        "stop the agent",
        ("cancel",),
        available=_can_cancel,
        confirm=_confirm_cancel,
    ),
    Command(
        "approve",
        TASK,
        (GLOBAL,),
        ("a",),
        "approve",
        ("approve",),
        available=_can_approve,
        confirm=_confirm_approve,
    ),
    Command(
        "reject",
        TASK,
        (GLOBAL,),
        ("x",),
        "send back with a note",
        ("reject",),
        arg="note",
        available=_at_gate,
        confirm=_confirm_reject,
    ),
    Command("refresh", APP, (GLOBAL,), ("R",), "refresh", ("refresh",)),
    Command("command_line", APP, (GLOBAL,), (":",), "command line"),
    Command("help", APP, (GLOBAL,), ("?",), "help: every command", ("help",)),
    Command("quit", APP, (GLOBAL,), ("q",), "quit", ("quit", "q")),
)


def registry_problems(commands: tuple[Command, ...]) -> list[str]:
    problems: list[str] = []
    ids: set[str] = set()
    names: dict[str, str] = {}
    for command in commands:
        if command.id in ids:
            problems.append(f"{command.id}: duplicate id")
        ids.add(command.id)
        for name in command.names:
            if not name or " " in name:
                problems.append(f"{command.id}: bad name {name!r}")
            if name in names:
                problems.append(f"{command.id}: :{name} is also {names[name]}")
            names[name] = command.id
    return problems


def resolve(commands: tuple[Command, ...], text: str) -> tuple[Command, str | None]:
    """Parse `name [arg]`; a unique prefix of a name is enough."""
    name, _, rest = text.strip().partition(" ")
    arg = rest.strip() or None
    if not name:
        raise CommandLineError("Type a command name")
    matches = [c for c in commands if name in c.names] or [
        c for c in commands if any(n.startswith(name) for n in c.names)
    ]
    if not matches:
        raise CommandLineError(f"Not a command: {name}")
    if len(matches) > 1:
        options = ", ".join(c.names[0] for c in matches)
        raise CommandLineError(f"{name} is ambiguous: {options}")
    command = matches[0]
    if arg and not command.arg:
        raise CommandLineError(f"{command.names[0]} takes no argument")
    return command, arg
