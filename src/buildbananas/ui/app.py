import asyncio
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import ClassVar

from textual import events, on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Input, Label

from buildbananas.core.commands import (
    BOARD,
    COMMANDS,
    DETAIL,
    PANES,
    Command,
    CommandLineError,
    Context,
    registry_problems,
    resolve,
)
from buildbananas.core.models import GATE_STATUS, WORKING_STATUS, Issue
from buildbananas.services.linear import (
    LinearError,
    approve,
    close_client,
    fetch_comments,
    fetch_discussion,
    fetch_issues,
    fetch_latest_handoff,
    finish_stage,
    reject,
    set_status,
)
from buildbananas.services.runner import (
    MAX_CONCURRENT_AGENTS,
    AgentError,
    AgentResult,
    build_build_prompt,
    build_design_prompt,
    run_build,
    run_design,
)
from buildbananas.services.worktree import WorktreeError, ensure_worktree, handoff_text
from buildbananas.ui.board_rows import TaskRow, stage_name
from buildbananas.ui.keys.engine import (
    KeyEngine,
    Mode,
    Option,
    PassThrough,
    Pending,
    Run,
)
from buildbananas.ui.keys.keymap import default_bindings, default_path, load_keymap
from buildbananas.ui.keys.tokens import from_key
from buildbananas.ui.theme import GRUVBOX_DARK_HARD
from buildbananas.ui.widgets.board import Board
from buildbananas.ui.widgets.command_line import CommandLine
from buildbananas.ui.widgets.detail import Detail
from buildbananas.ui.widgets.mode_line import ModeLine
from buildbananas.ui.widgets.top_bar import TopBar
from buildbananas.ui.widgets.which_key import WhichKey

WHICH_KEY_DELAY = 0.35
PENDING_TIMEOUT = 2.5
NARROW_WIDTH = 100
PANE_TARGETS = {BOARD: "#board", DETAIL: "#detail-body"}

Handler = Callable[[int | None, str | None], None]


def check_handlers(commands: tuple[Command, ...], handlers: dict[str, Handler]) -> None:
    problems = registry_problems(commands)
    ids = {command.id for command in commands}
    problems += [f"{i}: no handler" for i in sorted(ids - handlers.keys())]
    problems += [
        f"{i}: handler without a command" for i in sorted(handlers.keys() - ids)
    ]
    if problems:
        raise RuntimeError("; ".join(problems))


class RejectScreen(ModalScreen[str | None]):
    DEFAULT_CSS = """
    RejectScreen { align: center middle; }
    #reject-box {
        width: 70;
        height: auto;
        padding: 1 2;
        border: round $warning;
        background: $surface;
    }
    """
    BINDINGS: ClassVar = [("escape", "cancel", "Cancel")]

    def __init__(self, issue: Issue) -> None:
        super().__init__()
        self.issue = issue

    def compose(self) -> ComposeResult:
        with Vertical(id="reject-box"):
            yield Label(f"Reject {self.issue.identifier}: what should change?")
            yield Input(placeholder="Enter to send, Esc to cancel")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        comment = event.value.strip()
        if comment:
            self.dismiss(comment)

    def action_cancel(self) -> None:
        self.dismiss(None)


class BuildBananasApp(App):
    TITLE = "buildbananas"
    ALLOW_IN_MAXIMIZED_VIEW: ClassVar[str] = "TopBar, #status, WhichKey"
    ESCAPE_TO_MINIMIZE: ClassVar[bool] = False
    CSS = """
    Screen { layers: base overlay; }
    #board { width: 2fr; }
    #right { width: 3fr; }
    #chat { display: none; }
    #board, #detail {
        border: round $border-blurred;
        border-title-color: $text-muted;
        border-title-style: bold;
    }
    #board:focus, #detail:focus-within {
        border: round $border;
        border-title-color: $border;
    }
    #board.-maximized, #detail.-maximized { width: 1fr; height: 1fr; }
    #status { dock: bottom; height: auto; }
    """

    def __init__(
        self,
        api_key: str,
        project: str,
        repo: str | None,
        keymap_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.register_theme(GRUVBOX_DARK_HARD)
        self.theme = GRUVBOX_DARK_HARD.name
        self.api_key = api_key
        self.project = project
        self.repo = repo
        self.issues: dict[str, Issue] = {}
        self.agents: dict[str, str] = {}
        self.slots = asyncio.Semaphore(MAX_CONCURRENT_AGENTS)
        bindings, self.keymap_errors = load_keymap(
            default_bindings(COMMANDS), keymap_path or default_path()
        )
        self.keys = KeyEngine(bindings)
        self.commands = {command.id: command for command in COMMANDS}
        self.handlers: dict[str, Handler] = {
            "down": lambda count, _: self.move(count or 1),
            "up": lambda count, _: self.move(-(count or 1)),
            "top": lambda count, _: self.jump(count, end=False),
            "bottom": lambda count, _: self.jump(count, end=True),
            "half_page_down": lambda *_: self.half_page(1),
            "half_page_up": lambda *_: self.half_page(-1),
            "prev_group": lambda count, _: self.board.hop(-1, count or 1),
            "next_group": lambda count, _: self.board.hop(1, count or 1),
            "open": lambda *_: self.open_row(),
            "fold": lambda *_: self.board.toggle_fold(),
            "back": lambda *_: self.focus_pane(BOARD),
            "prev_tab": lambda count, _: self.detail.switch_tab(-(count or 1)),
            "next_tab": lambda count, _: self.detail.switch_tab(count or 1),
            "focus_board": lambda *_: self.focus_pane(BOARD),
            "focus_detail": lambda *_: self.focus_pane(DETAIL),
            "next_pane": lambda *_: self.cycle_pane(1),
            "prev_pane": lambda *_: self.cycle_pane(-1),
            "zoom": lambda *_: self.toggle_zoom(),
            "escape": lambda *_: self.escape(),
            "run": lambda *_: self.action_run(),
            "approve": lambda *_: self.action_approve(),
            "reject": lambda _, note: self.action_reject(note),
            "refresh": lambda *_: self.action_refresh(),
            "command_line": lambda *_: self.open_command_line(),
            "quit": lambda *_: self.exit(),
        }
        check_handlers(COMMANDS, self.handlers)
        self._key_timers: list[Timer] = []
        self._which_key_options: tuple[Option, ...] = ()
        self._return_pane = BOARD
        self._pane: str | None = None
        self.zoomed = False
        self.narrow = False

    def compose(self) -> ComposeResult:
        yield TopBar()
        with Horizontal(id="panes"):
            yield Board(id=BOARD)
            with Vertical(id="right"):
                yield Detail(id=DETAIL)
                yield Vertical(id="chat")
        yield WhichKey()
        with Vertical(id="status"):
            yield ModeLine()
            yield CommandLine()

    @property
    def board(self) -> Board:
        return self.query_one(Board)

    @property
    def detail(self) -> Detail:
        return self.query_one(Detail)

    async def on_unmount(self) -> None:
        await close_client()

    def on_mount(self) -> None:
        self.board.border_title = "Board"
        self.detail.border_title = "Detail"
        self.refresh_top_bar()
        self.board.focus()
        for error in self.keymap_errors:
            self.notify(error, title="Keymap", severity="warning", timeout=15)
        self.narrow = self.size.width < NARROW_WIDTH
        self.refresh_mode_line()
        self.action_refresh()

    def on_resize(self, event: events.Resize) -> None:
        narrow = event.size.width < NARROW_WIDTH
        if narrow != self.narrow:
            self.narrow = narrow
            self.apply_zoom()

    async def on_event(self, event: events.Event) -> None:
        # Sees every key before bindings and the focused widget; modal screens keep their own keys.
        if (
            isinstance(event, events.Key)
            and not event.is_forwarded
            and not isinstance(self.screen, ModalScreen)
            and self.handle_key(event)
        ):
            self.app_focus = True
            event.stop()
            event.prevent_default()
            return
        await super().on_event(event)

    def handle_key(self, event: events.Key) -> bool:
        was_command = self.keys.mode is Mode.COMMAND
        result = self.keys.feed(
            from_key(event.key, event.character), self.focused_pane()
        )
        if was_command and self.keys.mode is Mode.NORMAL:
            self.close_command_line()
        self.stop_key_timers()
        which_key = self.query_one(WhichKey)
        if isinstance(result, Pending):
            self._which_key_options = result.options
            if which_key.display:
                self.show_which_key()
            else:
                self._key_timers.append(
                    self.set_timer(WHICH_KEY_DELAY, self.show_which_key)
                )
        else:
            which_key.hide()
        if self.keys.pending:
            self._key_timers.append(
                self.set_timer(PENDING_TIMEOUT, self.cancel_pending_keys)
            )
        if isinstance(result, Run):
            self.dispatch(self.commands[result.command], result.count)
        self.refresh_mode_line()
        return not isinstance(result, PassThrough)

    def context(self) -> Context:
        return Context(self.highlighted_issue(), self.repo, self.agents)

    def dispatch(
        self, command: Command, count: int | None = None, arg: str | None = None
    ) -> None:
        problem = command.available(self.context())
        if problem:
            self.notify(problem, severity="warning", timeout=8)
            return
        self.handlers[command.id](count, arg)

    def show_which_key(self) -> None:
        if not self.keys.has_prefix:
            return
        context = self.context()
        unavailable = {
            option.command
            for option in self._which_key_options
            if option.command and self.commands[option.command].available(context)
        }
        self.query_one(WhichKey).show_options(
            self.keys.pending, self._which_key_options, unavailable
        )

    def open_command_line(self) -> None:
        self._return_pane = self.focused_pane() or BOARD
        self.keys.enter(Mode.COMMAND)
        self.query_one(CommandLine).open()

    def close_command_line(self, restore_focus: bool = True) -> None:
        command_line = self.query_one(CommandLine)
        if not command_line.is_open:
            return
        command_line.close()
        self.keys.enter(Mode.NORMAL)
        if restore_focus:
            self.focus_pane(self._return_pane)
        self.refresh_mode_line()

    @on(Input.Submitted, "CommandLine Input")
    def run_command_line(self, event: Input.Submitted) -> None:
        event.stop()
        self.close_command_line()
        if not event.value.strip():
            return
        try:
            command, arg = resolve(COMMANDS, event.value)
        except CommandLineError as error:
            self.notify(str(error), severity="error", timeout=8)
            return
        self.dispatch(command, arg=arg)

    def cancel_pending_keys(self) -> None:
        self.stop_key_timers()
        self.keys.reset()
        self.query_one(WhichKey).hide()
        self.refresh_mode_line()

    def stop_key_timers(self) -> None:
        for timer in self._key_timers:
            timer.stop()
        self._key_timers.clear()

    def refresh_mode_line(self) -> None:
        issue = self.highlighted_issue()
        tags = ["1 pane"] if self.narrow else ["zoom"] if self.zoomed else []
        self.query_one(ModeLine).show_state(
            self.keys.mode.value,
            self.focused_pane() or "",
            issue.identifier if issue else "",
            self.keys.pending,
            self.keys.last,
            tags,
        )

    def refresh_top_bar(self) -> None:
        waiting = sum(i.status == GATE_STATUS for i in self.issues.values())
        running = sum(state == "running" for state in self.agents.values())
        self.query_one(TopBar).show_counts(self.project, waiting, running)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        command_line = self.query_one(CommandLine)
        if command_line.is_open and event.widget not in command_line.query(Input):
            self.close_command_line(restore_focus=False)
        pane = self.focused_pane()
        if pane is not None and pane != self._pane:
            self._pane = pane
            self.zoomed = False
            self.apply_zoom()
        self.refresh_mode_line()

    def focused_pane(self) -> str | None:
        node = self.focused
        while node is not None:
            if node.id in PANES:
                return node.id
            node = node.parent
        return None

    def pane_target(self, pane: str) -> Widget:
        return self.query_one(PANE_TARGETS[pane])

    def focus_pane(self, pane: str) -> None:
        self.pane_target(pane).focus()

    def cycle_pane(self, step: int) -> None:
        current = self.focused_pane()
        position = PANES.index(current) if current in PANES else -1
        self.focus_pane(PANES[(position + step) % len(PANES)])

    def toggle_zoom(self) -> None:
        if self.narrow:
            self.notify("The window is narrow: one pane shows at a time already")
            return
        self.zoomed = not self.zoomed
        self.apply_zoom()

    def apply_zoom(self) -> None:
        pane = self._pane
        if pane is not None and (self.zoomed or self.narrow):
            self.screen.maximize(self.query_one(f"#{pane}"), container=False)
        else:
            self.screen.minimize()
        self.refresh_mode_line()

    def escape(self) -> None:
        if self.zoomed:
            self.zoomed = False
            self.apply_zoom()
        elif self.focused_pane() != BOARD:
            self.focus_pane(BOARD)

    def open_row(self) -> None:
        if isinstance(self.board.row, TaskRow):
            self.focus_pane(DETAIL)
        else:
            self.board.toggle_fold()

    def move(self, delta: int) -> None:
        pane = self.focused_pane()
        if pane == BOARD:
            self.board.move(delta)
        elif pane == DETAIL:
            self.detail.body.scroll_relative(y=delta, animate=False)

    def jump(self, line: int | None, end: bool) -> None:
        pane = self.focused_pane()
        if pane == BOARD:
            last = len(self.board.rows) - 1
            self.board.move_to(line - 1 if line else (last if end else 0))
        elif pane == DETAIL:
            body = self.detail.body
            if line:
                body.scroll_to(y=line - 1, animate=False)
            elif end:
                body.scroll_end(animate=False)
            else:
                body.scroll_home(animate=False)

    def half_page(self, direction: int) -> None:
        pane = self.focused_pane()
        if pane is None:
            return
        height = self.pane_target(pane).scrollable_content_region.height
        self.move(direction * max(1, height // 2))

    def action_refresh(self) -> None:
        self.run_worker(self.load_issues(), exclusive=True)

    def action_approve(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            self.run_worker(self.approve_issue(issue), exclusive=True)

    def action_reject(self, note: str | None = None) -> None:
        issue = self.highlighted_issue()
        if not issue:
            return
        if note:
            self.run_worker(self.reject_issue(issue, note), exclusive=True)
            return

        def send(comment: str | None) -> None:
            if comment:
                self.run_worker(self.reject_issue(issue, comment), exclusive=True)

        self.push_screen(RejectScreen(issue), send)

    def action_run(self) -> None:
        issue = self.highlighted_issue()
        if not issue:
            return
        self.set_agent(issue.identifier, "queued")
        self.run_worker(
            self.run_agent(issue),
            group=f"agent-{issue.identifier}",
            exit_on_error=False,
        )

    def set_agent(self, identifier: str, state: str | None) -> None:
        if state:
            self.agents[identifier] = state
        else:
            self.agents.pop(identifier, None)
        self.board.set_agents(self.agents)
        detail = self.detail
        if detail.issue and detail.issue.identifier == identifier:
            detail.set_agent(state)
        self.refresh_top_bar()

    async def run_agent(self, issue: Issue) -> None:
        role = "builder" if issue.stage == "build" else "designer"
        try:
            async with self.slots:
                self.set_agent(issue.identifier, "running")
                if role == "builder":
                    result = await self.build_stage(issue)
                else:
                    result = await self.design_stage(issue)
                await finish_stage(self.api_key, issue, role, result.text)
        except (LinearError, AgentError, WorktreeError) as error:
            self.notify(
                f"{issue.identifier}: {error}",
                title="Agent",
                severity="error",
                timeout=15,
            )
        else:
            self.notify(
                f"{issue.identifier} {issue.stage} ready for review (${result.cost_usd:.2f})"
            )
        finally:
            self.set_agent(issue.identifier, None)
        self.action_refresh()

    async def design_stage(self, issue: Issue) -> AgentResult:
        comments = await fetch_comments(self.api_key, issue)
        await self.mark_working(issue)
        return await run_design(self.repo or "", build_design_prompt(issue, comments))

    async def build_stage(self, issue: Issue) -> AgentResult:
        design = await fetch_latest_handoff(self.api_key, issue, "designer")
        if not design:
            raise LinearError(f"{issue.identifier} has no design comment to build from")
        comments = await fetch_comments(self.api_key, issue, handoffs=False)
        await self.mark_working(issue)
        worktree = await ensure_worktree(self.repo or "", issue.identifier)
        result = await run_build(
            str(worktree.path), build_build_prompt(issue, comments, design)
        )
        return AgentResult(await handoff_text(worktree, result.text), result.cost_usd)

    async def mark_working(self, issue: Issue) -> None:
        if issue.status != WORKING_STATUS:
            await set_status(self.api_key, issue, WORKING_STATUS)

    def highlighted_issue(self) -> Issue | None:
        return self.board.issue

    async def approve_issue(self, issue: Issue) -> None:
        try:
            next_stage = await approve(self.api_key, issue)
        except LinearError as error:
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            return
        self.notify(f"{issue.identifier} approved, now in {next_stage}")
        await self.load_issues(select=issue.identifier)

    async def reject_issue(self, issue: Issue, comment: str) -> None:
        try:
            await reject(self.api_key, issue, comment)
        except LinearError as error:
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            return
        self.notify(f"{issue.identifier} sent back to {issue.stage}")
        await self.load_issues(select=issue.identifier)

    async def load_issues(self, select: str | None = None) -> None:
        try:
            issues = await fetch_issues(self.api_key, self.project)
        except LinearError as error:
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            if not self.board.rows:
                self.detail.show_summary(f"_Could not load tasks: {error}_")
            return

        self.issues = {issue.identifier: issue for issue in issues}
        self.board.show(issues, self.agents, select)
        self.refresh_top_bar()

    def on_board_highlighted(self, event: Board.Highlighted) -> None:
        self.refresh_mode_line()
        row = event.row
        if isinstance(row, TaskRow):
            issue = row.issue
            self.detail.show_issue(issue, self.agents.get(issue.identifier))
            self.run_worker(
                partial(self.load_discussion, issue),
                group="discussion",
                exclusive=True,
            )
        elif row is not None:
            self.detail.show_summary(self.stage_summary(row.stage))
        else:
            self.detail.show_summary(f"_No issues in **{self.project}**._")

    def stage_summary(self, stage: str) -> str:
        group = [i for i in self.issues.values() if i.stage == stage]
        waiting = sum(i.status == GATE_STATUS for i in group)
        running = sum(self.agents.get(i.identifier) == "running" for i in group)
        return (
            f"# {stage_name(stage)}\n\n"
            f"{len(group)} tasks · {waiting} waiting for you · {running} running"
        )

    async def load_discussion(self, issue: Issue) -> None:
        try:
            handoff, feedback = await fetch_discussion(self.api_key, issue)
        except LinearError as error:
            self.detail.show_problem(issue.identifier, str(error))
            return
        self.detail.show_discussion(issue.identifier, handoff, feedback)
