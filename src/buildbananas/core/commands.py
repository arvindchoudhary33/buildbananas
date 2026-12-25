"""Every user action, defined once: keys, `:` names, help and later the chat's tools.

Front ends bind their own handlers by command id.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from buildbananas.core.models import (
    STAGES,
    Issue,
    gate_problem,
    role_of,
    sent_back_to,
)
from buildbananas.core.workflow import Workflow

GLOBAL = "global"
BOARD = "board"
DETAIL = "detail"
CHAT = "chat"
PANES = (BOARD, DETAIL, CHAT)
# Keys that act while the `/` line has the keyboard; every other key is typed.
SEARCH = "search"

# The list of every project: its own keys only, none of a project's.
OVERVIEW = "overview"
# Scopes whose keys are not layered over the global ones.
STANDALONE = (GLOBAL, OVERVIEW)

PANE_NAMES = {
    BOARD: "task list",
    DETAIL: "workspace",
    CHAT: "chat",
    OVERVIEW: "project list",
}

MOVE = "move"
WINDOWS = "panes"
WORKSPACE = "workspace"
TASK = "act"
INPUT = "chat"
FILTER = "find"
APP = "other"


@dataclass(frozen=True)
class Context:
    issue: Issue | None = None
    repo: str | None = None
    jobs: Mapping[str, str] = field(default_factory=dict)
    # The task whose chat is open in the dock.
    chat: str | None = None
    # The stage of the chat's checked final reply, when one is ready to post.
    final_stage: str | None = None
    # The console is open in the dock.
    console: bool = False
    # The dock sends to the agent of the chat task's running job.
    steering: bool = False
    # Tasks partway through the steps one `s` started.
    finishing: frozenset[str] = frozenset()
    workflow: Workflow = field(default_factory=Workflow)


@dataclass(frozen=True)
class Step:
    """One thing a command does; `id` tells the app which, `done` reports it."""

    id: str
    text: str
    done: str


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


def _repo_problem(ctx: Context) -> str | None:
    if not ctx.repo or not os.path.isdir(ctx.repo):
        return "No repo: start buildbananas in a git repo, or set BUILDBANANAS_REPO in .env"
    return None


def _finishing(ctx: Context, identifier: str) -> str | None:
    if identifier in ctx.finishing:
        return f"{identifier} is partway through its steps: wait for them to finish"
    return None


def _can_run(ctx: Context) -> str | None:
    issue = ctx.issue
    if not issue:
        return "No task selected"
    if problem := _finishing(ctx, issue.identifier):
        return problem
    if issue.identifier in ctx.jobs:
        return f"{issue.identifier} already has an agent ({ctx.jobs[issue.identifier]})"
    if problem := _repo_problem(ctx):
        return problem
    if issue.stage not in STAGES:
        return f"{issue.identifier} has no stage label"
    if issue.identifier == ctx.chat:
        return None
    if issue.status == ctx.workflow.gate and issue.stage in GATE_STEPS:
        return None
    if issue.status == ctx.workflow.gate:
        return (
            f"The verification of {issue.identifier} is {ctx.workflow.gate}: approve it "
            f"with a ({ctx.workflow.done}), or send it back to build with x"
        )
    if issue.status not in (ctx.workflow.new, ctx.workflow.working):
        return f"{issue.identifier} is {issue.status}: approve or reject it first"
    return None


FINAL_NAMES = {"design": "design", "build": "build summary"}
APPROVE_DESIGN = Step("approve", "Approve: design → build", "approved the design")
CLOSE_CHAT = Step("close_chat", "Close the chat", "closed the chat")
START_BUILDER = Step("start", "Start the builder", "started the builder")
# What `s` does on a task waiting at a gate it can pass: approve, then run the next agent.
GATE_STEPS = {
    "design": (APPROVE_DESIGN, START_BUILDER),
    "build": (
        Step(
            "approve",
            "Approve: build → verify, with its worktree checked",
            "approved the build",
        ),
        Step("start", "Start the verifier", "started the verifier"),
    ),
}


def run_steps(ctx: Context) -> tuple[Step, ...]:
    """What `s` does on the selected task, in order.

    An open chat is finished first, and a stage waiting at the gate approved.
    """
    issue = _selected(ctx)
    role = role_of(issue.stage)
    start = Step("start", f"Start the {role}", f"started the {role}")
    if issue.identifier != ctx.chat:
        if issue.status == ctx.workflow.gate:
            return GATE_STEPS[issue.stage]
        return (start,)
    write = Step(
        "write",
        f"Write the final {FINAL_NAMES[issue.stage]}",
        f"wrote the final {FINAL_NAMES[issue.stage]}",
    )
    post = Step(
        "post",
        f"Post it on Linear as the {role} handoff",
        f"posted the {role} handoff",
    )
    written = () if ctx.final_stage == issue.stage else (write,)
    approve, start_next = GATE_STEPS[issue.stage]
    return (*written, post, approve, CLOSE_CHAT, start_next)


def numbered(question: str, steps: tuple[str, ...]) -> str:
    lines = "\n".join(f"{number}. {step}" for number, step in enumerate(steps, 1))
    return f"{question}\n\n{lines}"


def has_stage_chat(issue: Issue) -> bool:
    """An open design or build task; `c` on any other asks the console about it."""
    return issue.stage in ("design", "build") and not issue.closed


def _can_chat(ctx: Context) -> str | None:
    if not ctx.issue:
        return "No task selected"
    # A task with a job running opens on its agent, to steer it.
    if ctx.issue.identifier in ctx.jobs:
        return None
    return _repo_problem(ctx)


def _chat_open(ctx: Context) -> str | None:
    if ctx.chat or ctx.console:
        return None
    return "No chat is open: press c on a task, or C for the console"


def _task_chat_open(ctx: Context) -> str | None:
    if ctx.steering:
        return "The agent is still working and posts its own handoff when it finishes"
    if ctx.chat:
        return _finishing(ctx, ctx.chat)
    if ctx.console:
        return "The console has no handoff to post: use c on a task"
    return "No chat is open: press c on a task"


def _can_console(ctx: Context) -> str | None:
    return _repo_problem(ctx)


def _has_task(ctx: Context) -> str | None:
    return None if ctx.issue else "No task selected"


def _final_ready(ctx: Context) -> str | None:
    if problem := _task_chat_open(ctx):
        return problem
    if not ctx.final_stage:
        return "No final version yet: press Ctrl-s in the chat"
    return None


def _confirm_post(ctx: Context, _: str | None) -> str:
    role = role_of(ctx.final_stage or "")
    return (
        f"Post the chat's final {ctx.final_stage} as the {role} handoff on "
        f"{ctx.chat} and set {ctx.workflow.gate}?"
    )


def _can_cancel(ctx: Context) -> str | None:
    issue = ctx.issue
    if not issue:
        return "No task selected"
    if issue.identifier not in ctx.jobs:
        return f"{issue.identifier} has no agent running"
    return None


def _can_close(ctx: Context) -> str | None:
    issue = ctx.issue
    if not issue:
        return "No task selected"
    if issue.closed:
        return f"{issue.identifier} is {issue.status}"
    return _finishing(ctx, issue.identifier)


def _at_gate(ctx: Context) -> str | None:
    return gate_problem(ctx.issue, ctx.workflow) if ctx.issue else "No task selected"


def _confirm_run(ctx: Context, _: str | None) -> str:
    issue = _selected(ctx)
    steps = run_steps(ctx)
    if len(steps) > 1:
        then = "the build" if issue.stage == "design" else "its verification"
        verb = "Approve" if issue.identifier != ctx.chat else "Finish"
        question = f"{verb} the {issue.stage} of {issue.identifier} and start {then}?"
        return numbered(question, tuple(step.text for step in steps))
    role = role_of(issue.stage)
    question = f"Run the {role} on {issue.identifier}? Sets {ctx.workflow.working}."
    # Warn, never refuse: Linear relations are often stale.
    if issue.blockers:
        return f"Blocked by {', '.join(issue.blockers)}. {question}"
    return question


def _confirm_cancel(ctx: Context, _: str | None) -> str:
    issue = _selected(ctx)
    return (
        f"Stop the agent on {issue.identifier}? "
        f"It notes the stop in Linear; {ctx.workflow.working} goes back to {ctx.workflow.new}."
    )


def _confirm_approve(ctx: Context, _: str | None) -> str:
    issue = _selected(ctx)
    if issue.stage == STAGES[-1]:
        return f"Approve {issue.identifier}: {issue.stage} → {ctx.workflow.done}?"
    next_stage = STAGES[STAGES.index(issue.stage) + 1]
    return (
        f"Approve {issue.identifier}: {issue.stage} → {next_stage}, "
        f"status {ctx.workflow.working}?"
    )


def _confirm_reject(ctx: Context, note: str | None) -> str:
    issue = _selected(ctx)
    start = f"Send {issue.identifier} back to {sent_back_to(issue.stage)}"
    return f"{start} with this note:" if note is None else f'{start} with "{note}"?'


def _confirm_comment(ctx: Context, text: str | None) -> str:
    issue = _selected(ctx)
    start = f"Comment on {issue.identifier}"
    return f"{start}:" if text is None else f'{start}: "{text}"?'


def _confirm_new(ctx: Context, title: str | None) -> str:
    start = f"New {STAGES[0]} task, {ctx.workflow.new}"
    return f"{start}, titled:" if title is None else f'{start}: "{title}"?'


def _confirm_close(ctx: Context, _: str | None) -> str:
    issue = _selected(ctx)
    steps = close_steps(ctx)
    if len(steps) > 1:
        return numbered(f"Close {issue.identifier}?", steps)
    return f"Close {issue.identifier}? Sets {ctx.workflow.canceled}."


def close_steps(ctx: Context) -> tuple[str, ...]:
    issue = _selected(ctx)
    stop = ("Stop its agent and wait for it to end",)
    chat = ("Close its chat",)
    return (
        *(stop if issue.identifier in ctx.jobs else ()),
        f"Set {ctx.workflow.canceled}",
        *(chat if issue.identifier == ctx.chat else ()),
    )


def _confirm_quit(_: Context, __: str | None) -> str:
    return "Quit buildbananas? Agents keep running."


def _project_selected(ctx: Context) -> str | None:
    return None if ctx.repo else "No project selected"


def _confirm_forget(ctx: Context, _: str | None) -> str:
    return (
        f"Forget {ctx.repo}? It leaves this list until you open it again, "
        "and its agents keep running."
    )


def _selected(ctx: Context) -> Issue:
    # Questions are only written after `available` passed, which needs a task.
    assert ctx.issue is not None
    return ctx.issue


COMMANDS = (
    Command("down", MOVE, (*PANES, OVERVIEW), ("j", "<Down>"), "down"),
    Command("up", MOVE, (*PANES, OVERVIEW), ("k", "<Up>"), "up"),
    Command("top", MOVE, (*PANES, OVERVIEW), ("gg",), "top, or line [count]"),
    Command("bottom", MOVE, (*PANES, OVERVIEW), ("G",), "bottom, or line [count]"),
    Command("half_page_down", MOVE, PANES, ("<C-d>",), "half page down"),
    Command("half_page_up", MOVE, PANES, ("<C-u>",), "half page up"),
    Command("prev_group", MOVE, (BOARD,), ("{",), "previous group"),
    Command("next_group", MOVE, (BOARD,), ("}",), "next group"),
    Command(
        "next_decision",
        MOVE,
        (GLOBAL,),
        ("n",),
        "next task that needs you",
        ("next",),
    ),
    Command(
        "prev_decision",
        MOVE,
        (GLOBAL,),
        ("N",),
        "previous task that needs you",
        ("prev",),
    ),
    Command("open", MOVE, (BOARD,), ("l", "<CR>"), "open task, or fold", ("open",)),
    Command("open_project", MOVE, (OVERVIEW,), ("l", "<CR>"), "open the project"),
    Command(
        "focus_board",
        WINDOWS,
        (GLOBAL,),
        ("<C-w>h", "<Space>wh"),
        "task list",
        ("tasks",),
    ),
    Command(
        "focus_detail",
        WINDOWS,
        (GLOBAL,),
        ("<C-w>l", "<C-w>k", "<Space>wl", "<Space>wk"),
        "workspace",
        ("workspace",),
    ),
    Command(
        "focus_chat",
        WINDOWS,
        (GLOBAL,),
        ("<C-w>j", "<Space>wj"),
        "chat",
        ("chat-pane",),
        available=_chat_open,
    ),
    Command("back", WINDOWS, (DETAIL,), ("h",), "back to the task list"),
    Command("next_pane", WINDOWS, (GLOBAL,), ("<Tab>",), "next pane"),
    Command("prev_pane", WINDOWS, (GLOBAL,), ("<S-Tab>",), "previous pane"),
    Command(
        "zoom",
        WINDOWS,
        (GLOBAL,),
        ("f", "<C-w>o", "<C-w>z", "<Space>wo", "<Space>wz"),
        "zoom pane, or unzoom",
        ("zoom",),
    ),
    Command(
        "escape", WINDOWS, (GLOBAL, OVERVIEW), ("<Esc>",), "unzoom, back, clear filter"
    ),
    Command(
        "projects",
        WINDOWS,
        (GLOBAL,),
        ("P",),
        "every project",
        ("projects",),
    ),
    Command(
        "prev_tab",
        WORKSPACE,
        (GLOBAL,),
        ("H", "gT"),
        "previous tab",
        ("tabprev",),
    ),
    Command("next_tab", WORKSPACE, (GLOBAL,), ("L", "gt"), "next tab", ("tabnext",)),
    Command("log_tab", WORKSPACE, (GLOBAL,), ("gl",), "log tab", ("log",)),
    Command(
        "fold",
        WORKSPACE,
        (BOARD, DETAIL),
        ("za",),
        "fold or unfold",
        ("fold",),
    ),
    Command("section", WORKSPACE, (DETAIL,), ("<CR>",), "fold or unfold the section"),
    Command(
        "unfold_all", WORKSPACE, (BOARD, DETAIL), ("zR",), "unfold all", ("unfold-all",)
    ),
    Command("fold_all", WORKSPACE, (BOARD, DETAIL), ("zM",), "fold all", ("fold-all",)),
    Command(
        "chat",
        WORKSPACE,
        (BOARD, DETAIL),
        ("c",),
        "chat, steer, or ask the console",
        ("chat",),
        available=_can_chat,
    ),
    Command(
        "chats",
        WORKSPACE,
        (BOARD, DETAIL),
        ("gc",),
        "list every chat, to open one",
        ("chats",),
    ),
    Command(
        "console",
        WORKSPACE,
        (BOARD, DETAIL),
        ("C",),
        "console: chat across all tasks",
        ("console",),
        arg="new",
        available=_can_console,
    ),
    Command(
        "setup",
        WORKSPACE,
        (BOARD, DETAIL),
        (),
        "set up Linear and the guides",
        ("setup",),
        available=_can_console,
    ),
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
        available=_at_gate,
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
    Command(
        "comment",
        TASK,
        (GLOBAL,),
        (),
        "comment on the task",
        ("comment",),
        arg="text",
        available=_has_task,
        confirm=_confirm_comment,
    ),
    Command(
        "new_task",
        TASK,
        (BOARD, DETAIL),
        ("o",),
        "new task",
        ("new",),
        arg="title",
        confirm=_confirm_new,
    ),
    Command(
        "close_task",
        TASK,
        (BOARD, DETAIL),
        ("dd",),
        "close the task",
        ("close-task",),
        available=_can_close,
        confirm=_confirm_close,
    ),
    Command(
        "copy_id",
        TASK,
        (BOARD, DETAIL),
        ("yi",),
        "copy the task ID",
        ("copy-id",),
        available=_has_task,
    ),
    Command(
        "copy_url",
        TASK,
        (BOARD, DETAIL),
        ("yu",),
        "copy the Linear link",
        ("copy-url",),
        available=_has_task,
    ),
    Command(
        "copy_branch",
        TASK,
        (BOARD, DETAIL),
        ("yb",),
        "copy the build branch",
        ("copy-branch",),
        available=_has_task,
    ),
    Command(
        "copy_commit",
        TASK,
        (BOARD, DETAIL),
        ("yc",),
        "copy the commit commands",
        ("copy-commit",),
        available=_has_task,
    ),
    Command(
        "open_linear",
        TASK,
        (BOARD, DETAIL),
        ("gx",),
        "open in Linear",
        ("linear",),
        available=_has_task,
    ),
    Command("insert", INPUT, (CHAT,), ("i",), "insert before the cursor"),
    Command("append", INPUT, (CHAT,), ("a",), "insert after the cursor"),
    Command("insert_line_start", INPUT, (CHAT,), ("I",), "insert at line start"),
    Command("append_line_end", INPUT, (CHAT,), ("A",), "insert at line end"),
    Command("open_line", INPUT, (CHAT,), ("o",), "insert on a new line below"),
    Command(
        "send",
        INPUT,
        (CHAT,),
        ("<CR>",),
        "send the message",
        ("send",),
        available=_chat_open,
    ),
    Command(
        "interrupt",
        INPUT,
        (CHAT,),
        ("<Esc>",),
        "stop the running reply, or back",
        ("interrupt",),
        available=_chat_open,
    ),
    Command(
        "yank_reply",
        INPUT,
        (CHAT,),
        ("yy",),
        "yank the last reply",
        ("yank",),
        available=_chat_open,
    ),
    Command(
        "finalize",
        INPUT,
        (CHAT,),
        ("<C-s>",),
        "ask for the final version",
        ("finalize",),
        available=_task_chat_open,
    ),
    Command(
        "post",
        INPUT,
        (CHAT,),
        (),
        "post the final as the handoff",
        ("post",),
        available=_final_ready,
        confirm=_confirm_post,
    ),
    Command("cursor_left", INPUT, (CHAT,), ("h",), "left"),
    Command("cursor_right", INPUT, (CHAT,), ("l",), "right"),
    Command("word_next", INPUT, (CHAT,), ("w",), "next word"),
    Command("word_back", INPUT, (CHAT,), ("b",), "previous word"),
    Command("word_end", INPUT, (CHAT,), ("e",), "end of word"),
    Command("line_start", INPUT, (CHAT,), ("0",), "start of line"),
    Command("line_end", INPUT, (CHAT,), ("$",), "end of line"),
    Command("delete_word", INPUT, (CHAT,), ("dw",), "delete word"),
    Command("change_word", INPUT, (CHAT,), ("cw",), "change word"),
    Command("delete_line", INPUT, (CHAT,), ("dd",), "delete line"),
    Command("delete_inner_word", INPUT, (CHAT,), ("diw",), "delete the word"),
    Command("delete_a_word", INPUT, (CHAT,), ("daw",), "delete the word and a space"),
    Command("change_inner_word", INPUT, (CHAT,), ("ciw",), "change the word"),
    Command("change_a_word", INPUT, (CHAT,), ("caw",), "change the word and a space"),
    Command("paste", INPUT, (CHAT,), ("p",), "paste after the cursor"),
    Command("undo", INPUT, (CHAT,), ("u",), "undo"),
    Command(
        "close_chat",
        INPUT,
        (CHAT,),
        ("q", "<C-w>q", "<Space>wq"),
        "close the chat",
        ("close",),
        available=_chat_open,
    ),
    Command("search", FILTER, (BOARD, DETAIL), ("/",), "filter the board as you type"),
    Command("search_down", FILTER, (SEARCH,), ("<C-n>",), "next task while typing"),
    Command("search_up", FILTER, (SEARCH,), ("<C-p>",), "previous task while typing"),
    Command(
        "filter",
        FILTER,
        (BOARD, DETAIL),
        (),
        "set or clear the filter",
        ("filter",),
        arg="text",
    ),
    Command(
        "stage_design",
        FILTER,
        (BOARD, DETAIL),
        ("<Space>fd",),
        "design only",
        ("stage-design",),
    ),
    Command(
        "stage_build",
        FILTER,
        (BOARD, DETAIL),
        ("<Space>fb",),
        "build only",
        ("stage-build",),
    ),
    Command(
        "stage_verify",
        FILTER,
        (BOARD, DETAIL),
        ("<Space>fv",),
        "verify only",
        ("stage-verify",),
    ),
    Command(
        "stage_all",
        FILTER,
        (BOARD, DETAIL),
        ("<Space>fa",),
        "every stage",
        ("stage-all",),
    ),
    Command("refresh", FILTER, (GLOBAL,), ("R",), "refresh from Linear", ("refresh",)),
    Command("command_line", APP, (GLOBAL,), (":",), "command line"),
    Command(
        "forget_project",
        APP,
        (OVERVIEW,),
        ("x",),
        "forget the project",
        ("forget",),
        available=_project_selected,
        confirm=_confirm_forget,
    ),
    Command("help", APP, (GLOBAL, OVERVIEW), ("?",), "help: every command", ("help",)),
    Command(
        "quit",
        APP,
        (GLOBAL, OVERVIEW),
        ("q",),
        "quit",
        ("quit", "q"),
        confirm=_confirm_quit,
    ),
)
# Moving a cursor, editing the chat text, or the same as a named command: a key, no `:` name.
KEY_ONLY = frozenset(
    {
        "down",
        "up",
        "top",
        "bottom",
        "half_page_down",
        "half_page_up",
        "prev_group",
        "next_group",
        "back",
        "open_project",
        "next_pane",
        "prev_pane",
        "escape",
        "section",
        "insert",
        "append",
        "insert_line_start",
        "append_line_end",
        "open_line",
        "cursor_left",
        "cursor_right",
        "word_next",
        "word_back",
        "word_end",
        "line_start",
        "line_end",
        "delete_word",
        "change_word",
        "delete_line",
        "delete_inner_word",
        "delete_a_word",
        "change_inner_word",
        "change_a_word",
        "paste",
        "undo",
        "search",
        "search_down",
        "search_up",
        "command_line",
    }
)


def registry_problems(
    commands: tuple[Command, ...], key_only: frozenset[str] = KEY_ONLY
) -> list[str]:
    problems: list[str] = []
    ids: set[str] = set()
    names: dict[str, str] = {}
    for command in commands:
        if command.id in ids:
            problems.append(f"{command.id}: duplicate id")
        ids.add(command.id)
        if command.id in key_only and command.names:
            problems.append(f"{command.id}: is key only but has a : name")
        if command.id not in key_only and not command.names:
            problems.append(f"{command.id}: has no : name")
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


def scoped(
    commands: tuple[Command, ...], scopes: tuple[str, ...]
) -> tuple[Command, ...]:
    """The commands that work somewhere in `scopes`."""
    return tuple(c for c in commands if set(c.scopes) & set(scopes))
