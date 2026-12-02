import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import ClassVar

from textual import events, on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Input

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
from buildbananas.core.models import WORKING_STATUS, Comment, Issue, latest_handoff
from buildbananas.services.linear import (
    LinearError,
    approve,
    close_client,
    fetch_comments,
    fetch_issues,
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
from buildbananas.state import cache as cache_files
from buildbananas.state import view as view_files
from buildbananas.state.cache import Cache
from buildbananas.state.files import WriteError, project_folder
from buildbananas.state.store import Event, SelectionChanged, Store
from buildbananas.state.view import View, load_view, save_view
from buildbananas.ui.board_rows import TaskRow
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
from buildbananas.ui.widgets.command_line import COMMAND_PROMPT, CommandLine
from buildbananas.ui.widgets.confirm_line import ConfirmLine
from buildbananas.ui.widgets.detail import Detail
from buildbananas.ui.widgets.mode_line import ModeLine
from buildbananas.ui.widgets.top_bar import TopBar
from buildbananas.ui.widgets.which_key import WhichKey

WHICH_KEY_DELAY = 0.35
PENDING_TIMEOUT = 2.5
NARROW_WIDTH = 100
VIEW_SAVE_INTERVAL = 2.0
PANE_TARGETS = {BOARD: "#board", DETAIL: "#detail-body"}

Handler = Callable[[int | None, str | None], None]
CANCELLED = "Cancelled: nothing changed"


@dataclass(frozen=True)
class Question:
    """A write waiting for its answer, tied to the task and pane it was asked on."""

    command: Command
    identifier: str | None
    pane: str
    count: int | None
    arg: str | None


def check_handlers(commands: tuple[Command, ...], handlers: dict[str, Handler]) -> None:
    problems = registry_problems(commands)
    ids = {command.id for command in commands}
    problems += [f"{i}: no handler" for i in sorted(ids - handlers.keys())]
    problems += [
        f"{i}: handler without a command" for i in sorted(handlers.keys() - ids)
    ]
    if problems:
        raise RuntimeError("; ".join(problems))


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
        cache_root: Path | None = None,
        state_root: Path | None = None,
    ) -> None:
        super().__init__()
        self.register_theme(GRUVBOX_DARK_HARD)
        self.theme = GRUVBOX_DARK_HARD.name
        self.api_key = api_key
        self.project = project
        self.repo = repo
        self.store = Store()
        self.cache = Cache(
            project_folder(cache_root or cache_files.default_root(), project)
        )
        self.view_folder = project_folder(
            state_root or view_files.default_root(), project
        )
        self.saved_view: View | None = None
        self.write_warned = False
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
            "reject": lambda _, note: self.action_reject(note or ""),
            "refresh": lambda *_: self.action_refresh(),
            "command_line": lambda *_: self.open_command_line(),
            "quit": lambda *_: self.exit(),
        }
        check_handlers(COMMANDS, self.handlers)
        self._key_timers: list[Timer] = []
        self._which_key_options: tuple[Option, ...] = ()
        self._return_pane = BOARD
        self._question: Question | None = None
        self._pane: str | None = None
        self.zoomed = False
        self.narrow = False

    def compose(self) -> ComposeResult:
        yield TopBar(self.store, self.project)
        with Horizontal(id="panes"):
            yield Board(self.store, id=BOARD)
            with Vertical(id="right"):
                yield Detail(self.store, self.project, id=DETAIL)
                yield Vertical(id="chat")
        yield WhichKey()
        with Vertical(id="status"):
            yield ModeLine()
            yield ConfirmLine()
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
        self.store.subscribe(self.on_store)
        for error in self.keymap_errors:
            self.notify(error, title="Keymap", severity="warning", timeout=15)
        self.narrow = self.size.width < NARROW_WIDTH
        self.restore_view()
        self.refresh_mode_line()
        self.load_cache()
        self.action_refresh()
        self.set_interval(VIEW_SAVE_INTERVAL, self.save_view)

    def exit(self, *args, **kwargs) -> None:
        self.save_view()
        super().exit(*args, **kwargs)

    def restore_view(self) -> None:
        view = load_view(self.view_folder)
        self.saved_view = view
        if view is None:
            self.board.focus()
            return
        self.board.restore(
            view.selected, view.board_line, view.folded, view.open_closed
        )
        self.detail.restore(view.selected, view.tab, view.detail_scroll)
        self.focus_pane(view.pane if view.pane in PANES else BOARD)

    def current_view(self) -> View:
        board, detail = self.board, self.detail
        return View(
            selected=self.store.selected,
            board_line=board.cursor - round(board.scroll_y),
            folded=tuple(sorted(board.folded)),
            open_closed=tuple(sorted(board.open_closed)),
            tab=detail.tab,
            detail_scroll=detail.scroll_position,
            pane=self.focused_pane() or BOARD,
        )

    def save_view(self) -> None:
        # Nothing to save until the board has rows, or a slow start would forget the saved view.
        if self.board.restoring or self.store.selected is None:
            return
        view = self.current_view()
        if view != self.saved_view:
            self.saved_view = view
            self.write_file(lambda: save_view(self.view_folder, view))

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
        token = from_key(event.key, event.character)
        if self.keys.mode is Mode.CONFIRM:
            self.answer_confirm(token)
            return True
        was_command = self.keys.mode is Mode.COMMAND
        result = self.keys.feed(token, self.focused_pane())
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
        return Context(self.highlighted_issue(), self.repo, self.store.jobs)

    def dispatch(
        self,
        command: Command,
        count: int | None = None,
        arg: str | None = None,
        answered: bool = False,
    ) -> None:
        context = self.context()
        problem = command.available(context)
        if problem:
            self.notify(problem, severity="warning", timeout=8)
            return
        if not answered and (command.confirm or (command.arg and arg is None)):
            self.ask(command, context, count, arg)
            return
        self.handlers[command.id](count, arg)

    def ask(
        self, command: Command, context: Context, count: int | None, arg: str | None
    ) -> None:
        self.cancel_question()
        issue = context.issue
        question = Question(
            command,
            issue.identifier if issue else None,
            self.focused_pane() or self._return_pane,
            count,
            arg,
        )
        if command.arg and arg is None:
            prompt = (
                command.confirm(context, None)
                if command.confirm
                else f"{command.arg}: "
            )
            self.open_command_line(prompt)
            self._question = question
            return
        assert command.confirm is not None
        self._question = question
        self.keys.enter(Mode.CONFIRM)
        self.query_one(ConfirmLine).ask(command.confirm(context, arg))
        self.refresh_mode_line()

    def answer_confirm(self, token: str) -> None:
        question = self._question
        self._question = None
        self.end_confirm()
        if question and token == "y":
            self.answer(question, question.arg)
        else:
            self.notify(CANCELLED)

    def answer(self, question: Question, arg: str | None) -> None:
        issue = self.highlighted_issue()
        if (issue.identifier if issue else None) != question.identifier:
            self.notify(
                f"The selected task changed. {CANCELLED}",
                severity="warning",
                timeout=8,
            )
            return
        self.dispatch(question.command, question.count, arg, answered=True)

    def cancel_question(self) -> None:
        if self._question is None:
            return
        self._question = None
        self.end_confirm()
        self.notify(CANCELLED)

    def end_confirm(self) -> None:
        self.query_one(ConfirmLine).hide()
        if self.keys.mode is Mode.CONFIRM:
            self.keys.enter(Mode.NORMAL)
        self.refresh_mode_line()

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

    def open_command_line(self, prompt: str = COMMAND_PROMPT) -> None:
        self._return_pane = self.focused_pane() or self._return_pane
        self.keys.enter(Mode.COMMAND)
        self.query_one(CommandLine).open(prompt)

    def close_command_line(self, restore_focus: bool = True) -> None:
        command_line = self.query_one(CommandLine)
        if not command_line.is_open:
            return
        command_line.close()
        self.keys.enter(Mode.NORMAL)
        if restore_focus:
            self.focus_pane(self._return_pane)
        self.cancel_question()
        self.refresh_mode_line()

    @on(Input.Submitted, "CommandLine Input")
    def run_command_line(self, event: Input.Submitted) -> None:
        event.stop()
        question, self._question = self._question, None
        self.close_command_line()
        value = event.value.strip()
        if question:
            if value:
                self.answer(question, value)
            else:
                self.notify(CANCELLED)
            return
        if not value:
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

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        # Read the focus now, not the event's widget: a late event from a
        # restored pane must not close a prompt that opened after it.
        command_line = self.query_one(CommandLine)
        if command_line.is_open and self.focused not in command_line.query(Input):
            self.close_command_line(restore_focus=False)
        pane = self.focused_pane()
        question = self._question
        if self.keys.mode is Mode.CONFIRM and question and pane != question.pane:
            self.cancel_question()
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
        self.run_worker(self.load_issues(), group="issues", exclusive=True)
        issue = self.highlighted_issue()
        if issue:
            self.reload_comments(issue)

    def action_approve(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            self.run_worker(self.approve_issue(issue), exclusive=True)

    def action_reject(self, note: str) -> None:
        issue = self.highlighted_issue()
        if issue and note:
            self.run_worker(self.reject_issue(issue, note), exclusive=True)

    def action_run(self) -> None:
        issue = self.highlighted_issue()
        if not issue:
            return
        self.store.set_job(issue.identifier, "queued")
        self.run_worker(
            self.run_agent(issue),
            group=f"agent-{issue.identifier}",
            exit_on_error=False,
        )

    async def run_agent(self, issue: Issue) -> None:
        role = "builder" if issue.stage == "build" else "designer"
        try:
            async with self.slots:
                self.store.set_job(issue.identifier, "running")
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
            self.store.set_job(issue.identifier, None)
        self.run_worker(self.load_issues(), group="issues", exclusive=True)
        self.reload_comments(issue, group=f"comments-{issue.identifier}")

    async def design_stage(self, issue: Issue) -> AgentResult:
        comments = await self.fetch_comments(issue)
        await self.mark_working(issue)
        return await run_design(self.repo or "", build_design_prompt(issue, comments))

    async def build_stage(self, issue: Issue) -> AgentResult:
        comments = await self.fetch_comments(issue)
        design = latest_handoff(comments, "designer")
        if not design:
            raise LinearError(f"{issue.identifier} has no design comment to build from")
        feedback = [c for c in comments if not c.is_handoff]
        await self.mark_working(issue)
        worktree = await ensure_worktree(self.repo or "", issue.identifier)
        result = await run_build(
            str(worktree.path), build_build_prompt(issue, feedback, design)
        )
        return AgentResult(await handoff_text(worktree, result.text), result.cost_usd)

    async def mark_working(self, issue: Issue) -> None:
        if issue.status != WORKING_STATUS:
            await set_status(self.api_key, issue, WORKING_STATUS)

    def highlighted_issue(self) -> Issue | None:
        return self.store.selected_issue

    async def approve_issue(self, issue: Issue) -> None:
        try:
            next_stage = await approve(self.api_key, issue)
        except LinearError as error:
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            return
        self.notify(f"{issue.identifier} approved, now in {next_stage}")
        await self.load_issues()

    async def reject_issue(self, issue: Issue, comment: str) -> None:
        try:
            await reject(self.api_key, issue, comment)
        except LinearError as error:
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            return
        self.notify(f"{issue.identifier} sent back to {issue.stage}")
        self.reload_comments(issue, group=f"comments-{issue.identifier}")
        await self.load_issues()

    def load_cache(self) -> None:
        cached = self.cache.load_issues()
        if cached is None:
            return
        issues, saved_at = cached
        self.store.set_issues(issues, "cached", saved_at)
        self.run_worker(self.load_cached_comments(issues), group="cache")

    async def load_cached_comments(self, issues: list[Issue]) -> None:
        for issue in issues:
            comments = await asyncio.to_thread(
                self.cache.load_comments, issue.identifier
            )
            if comments is not None:
                self.store.prime_comments(issue.identifier, comments)

    def write_file(self, write: Callable[[], None]) -> None:
        try:
            write()
        except WriteError as error:
            if not self.write_warned:
                self.write_warned = True
                self.notify(str(error), title="Disk", severity="warning", timeout=10)

    async def load_issues(self) -> None:
        self.store.start_refresh()
        try:
            issues = await fetch_issues(self.api_key, self.project)
        except LinearError as error:
            self.store.end_refresh(str(error))
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            return
        fetched_at = time.time()
        self.store.set_issues(issues, "live", fetched_at)
        self.store.end_refresh()
        self.write_file(lambda: self.cache.save_issues(issues, fetched_at))

    async def fetch_comments(self, issue: Issue) -> list[Comment]:
        """Always from Linear; the store and the cache take the fresh copy."""
        comments = await fetch_comments(self.api_key, issue)
        self.store.set_comments(issue.identifier, comments)
        self.write_file(lambda: self.cache.save_comments(issue.identifier, comments))
        return comments

    def reload_comments(self, issue: Issue, group: str = "discussion") -> None:
        # The selected task shares one group, so moving on cancels the last fetch.
        self.run_worker(
            partial(self.load_discussion, issue), group=group, exclusive=True
        )

    def on_store(self, event: Event) -> None:
        if isinstance(event, SelectionChanged):
            if self.keys.mode is Mode.CONFIRM:
                self.cancel_question()
            self.refresh_mode_line()
            issue = self.highlighted_issue()
            if issue:
                self.reload_comments(issue)

    async def load_discussion(self, issue: Issue) -> None:
        try:
            await self.fetch_comments(issue)
        except LinearError as error:
            if issue.identifier in self.store.comments:
                self.notify(
                    f"{issue.identifier}: could not refresh comments: {error}",
                    title="Linear",
                    severity="warning",
                    timeout=8,
                )
            else:
                self.detail.show_problem(issue.identifier, str(error))
