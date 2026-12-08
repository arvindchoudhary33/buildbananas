import asyncio
import contextlib
import os
import shlex
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import ClassVar

from textual import events, on
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.containers import Horizontal, Vertical
from textual.notifications import SeverityLevel
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Input

from buildbananas.core.build_report import branch_of, commands_of, tree_of
from buildbananas.core.commands import (
    BOARD,
    CHAT,
    COMMANDS,
    DETAIL,
    PANE_NAMES,
    PANES,
    Command,
    CommandLineError,
    Context,
    Step,
    has_stage_chat,
    registry_problems,
    resolve,
    run_steps,
)
from buildbananas.core.jobs import DIED, STOPPED, Job, describe, stop_note, superseded
from buildbananas.core.models import (
    CONSOLE_TAG,
    OPERATOR_TAG,
    STAGES,
    Comment,
    Issue,
    latest_handoff,
    role_of,
)
from buildbananas.core.settings import DEFAULT_STALL_MINUTES
from buildbananas.core.workflow import Workflow
from buildbananas.services.chat import (
    ChatError,
    DockSession,
    final_problem,
    final_prompt,
    open_console,
    open_task_chat,
)
from buildbananas.services.console import (
    SETUP_REQUEST,
    ConsoleActionError,
    console_tools,
)
from buildbananas.services.jobs import (
    JobControlError,
    cancel_job,
    read_jobs,
    settle_death,
    start_job,
)
from buildbananas.services.linear import (
    LinearError,
    add_comment,
    approve,
    close_client,
    create_issue,
    fetch_comments,
    fetch_issue,
    fetch_issues,
    finish_stage,
    record_stop,
    reject,
    set_status,
)
from buildbananas.services.steer import JobSteer
from buildbananas.services.worktree import (
    NoChangesError,
    WorktreeError,
    changes_between,
    check_handoff,
    ensure_worktree,
    handoff_text,
    worktree_tree,
)
from buildbananas.state import cache as cache_files
from buildbananas.state import job_files
from buildbananas.state import view as view_files
from buildbananas.state.cache import Cache
from buildbananas.state.files import WriteError, project_folder
from buildbananas.state.store import Event, Filter, SelectionChanged, Store
from buildbananas.state.view import View, load_view, save_view
from buildbananas.ui import vim
from buildbananas.ui.board_rows import DONE, TaskRow
from buildbananas.ui.keys.engine import (
    KeyEngine,
    Mode,
    Option,
    PassThrough,
    Pending,
    Run,
    Unbound,
)
from buildbananas.ui.keys.keymap import default_bindings, default_path, load_keymap
from buildbananas.ui.keys.tokens import display, from_key
from buildbananas.ui.theme import ROSE_PINE
from buildbananas.ui.widgets.board import Board
from buildbananas.ui.widgets.chat_dock import ChatDock
from buildbananas.ui.widgets.chat_input import ChatInput
from buildbananas.ui.widgets.command_line import CommandLine
from buildbananas.ui.widgets.detail import LOG, Detail
from buildbananas.ui.widgets.help_screen import HelpScreen, footer, help_sections
from buildbananas.ui.widgets.question_dialog import QuestionDialog
from buildbananas.ui.widgets.status_line import StatusLine
from buildbananas.ui.widgets.toast import ToastBar
from buildbananas.ui.widgets.which_key import WhichKey

WHICH_KEY_DELAY = 0.35
PENDING_TIMEOUT = 2.5
NARROW_WIDTH = 100
VIEW_SAVE_INTERVAL = 2.0
JOB_POLL_INTERVAL = 2.0
# A job gets TimeoutStopSec (60s) to stop, then a few seconds to record it.
STOP_WAIT_SECONDS = 90.0
STOP_POLL_SECONDS = 0.5
CTRL_BRACKET = "ctrl+left_square_bracket"
PANE_TARGETS = {BOARD: "#board", DETAIL: "#detail-body", CHAT: "#chat-input"}

Handler = Callable[[int | None, str | None], None]
CANCELLED = "Nothing changed"
VERIFIED_CHANGED = (
    "The worktree of {identifier} changed since it was verified: send it back to "
    "build with x"
)
NO_FOLDS = "Nothing to fold in the chat"


class StepError(Exception):
    """A step that cannot go on; the message says why, and what to do."""


@dataclass(frozen=True)
class Question:
    """A write waiting for its answer, tied to the task it was asked about."""

    command: Command
    identifier: str | None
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


class ConsoleHost:
    """What the console's tools see of the app: the board, and the key actions."""

    def __init__(self, app: "BuildBananasApp") -> None:
        self.app = app

    def tasks(self) -> list[Issue]:
        return list(self.app.store.issues.values())

    def agent(self, identifier: str) -> str | None:
        job = self.app.store.agent(identifier)
        return describe(job, time.time()) if job else None

    async def comments(self, issue: Issue) -> tuple[Comment, ...]:
        cached = self.app.store.comments.get(issue.identifier)
        if cached is not None:
            return tuple(cached)
        try:
            return tuple(await self.app.fetch_comments(issue))
        except LinearError as error:
            raise ConsoleActionError(str(error)) from error

    def job_log(self, identifier: str) -> str | None:
        path = job_files.job_folder(self.app.jobs_root, identifier) / job_files.LOG_FILE
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def context_for(self, issue: Issue | None) -> Context:
        return self.app.context_for(issue)

    async def ask(self, title: str, question: str) -> bool:
        return await self.app.ask_console(title, question)

    async def perform(self, command: str, issue: Issue | None, arg: str | None) -> str:
        app = self.app
        try:
            if command == "new_task":
                done = await app.created(arg or "")
            elif issue is None:
                raise ConsoleActionError(f"The console needs a task for {command}")
            elif command == "run":
                done, warning = await app.ran(issue)
                done = f"{done}. {warning}" if warning else done
            elif command == "cancel":
                done = await app.stopped(issue.identifier, "stopped from the console")
            elif command == "approve":
                done = await app.approved(issue)
            elif command == "reject":
                done = await app.rejected(issue, f"{CONSOLE_TAG} {arg}")
            elif command == "comment":
                done = await app.commented(issue, f"{CONSOLE_TAG} {arg}")
            elif command == "close_task":
                done = await app.closed(issue)
            else:
                raise ConsoleActionError(f"The console cannot run {command}")
        except (LinearError, JobControlError, WorktreeError, StepError) as error:
            raise ConsoleActionError(str(error)) from error
        app.notify(done)
        return done


class BuildBananasApp(App):
    TITLE = "buildbananas"
    ALLOW_IN_MAXIMIZED_VIEW: ClassVar[str] = "#status, WhichKey, ToastBar"
    ESCAPE_TO_MINIMIZE: ClassVar[bool] = False
    CSS = """
    Screen { layers: base overlay; color: $text-normal; }
    #board { width: 36%; }
    #right { width: 1fr; }
    #chat { display: none; }
    #board, #detail, #chat {
        border: round $border-blurred;
        border-title-color: $text-muted;
        border-subtitle-color: $text-muted;
    }
    #board:focus, #detail:focus-within, #chat:focus-within {
        border: round $border;
        border-title-color: $border;
    }
    #board.-maximized, #detail.-maximized, #chat.-maximized {
        width: 1fr;
        height: 1fr;
    }
    #status { dock: bottom; height: auto; }
    """

    def __init__(
        self,
        api_key: str,
        workflow: Workflow,
        repo: str | None,
        keymap_path: Path | None = None,
        cache_root: Path | None = None,
        state_root: Path | None = None,
        stall_minutes: int = DEFAULT_STALL_MINUTES,
        chat_budget_usd: float | None = None,
        folder: str = TITLE,
    ) -> None:
        super().__init__()
        self.register_theme(ROSE_PINE)
        self.theme = ROSE_PINE.name
        self.api_key = api_key
        self.workflow = workflow
        project = workflow.project
        self.repo = repo
        # The board is titled after the folder you work in, not the Linear project.
        self.folder = folder
        self.store = Store(workflow)
        self.cache = Cache(
            project_folder(cache_root or cache_files.default_root(), project)
        )
        self.view_folder = project_folder(
            state_root or view_files.default_root(), project
        )
        self.saved_view: View | None = None
        self.write_warned = False
        # Jobs share the state root with the view, outside any project folder.
        self.jobs_root = state_root or job_files.default_root()
        self.stall_minutes = stall_minutes
        self.chat_budget_usd = chat_budget_usd
        self.chat_dock = ChatDock(id=CHAT)
        self.polling = False
        self.poll_warned = False
        self.stopping: set[str] = set()
        self.finishing: set[str] = set()
        # The step waiting for the final the chat of that generation writes.
        self._final_waiter: tuple[int, asyncio.Future[str | None]] | None = None
        self.notified: dict[str, float] = {}
        # Where the selected task's log was read up to: task, job run, offset.
        self.log_read: tuple[str, float, int] | None = None
        # The job poll and a new selection both read it: one at a time, or both
        # would read from the same offset and add its events twice.
        self.log_lock = asyncio.Lock()
        self.keymap_path = keymap_path or default_path()
        bindings, self.keymap_errors = load_keymap(
            default_bindings(COMMANDS), self.keymap_path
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
            "fold": lambda *_: self.fold(),
            "section": lambda *_: self.fold(),
            "unfold_all": lambda *_: self.fold_all(False),
            "fold_all": lambda *_: self.fold_all(True),
            "next_decision": lambda *_: self.next_decision(1),
            "prev_decision": lambda *_: self.next_decision(-1),
            "back": lambda *_: self.focus_pane(BOARD),
            "prev_tab": lambda count, _: self.detail.switch_tab(-(count or 1)),
            "next_tab": lambda count, _: self.detail.switch_tab(count or 1),
            "log_tab": lambda *_: self.show_tab(LOG),
            "focus_board": lambda *_: self.focus_pane(BOARD),
            "focus_detail": lambda *_: self.focus_pane(DETAIL),
            "focus_chat": lambda *_: self.focus_pane(CHAT),
            "next_pane": lambda *_: self.cycle_pane(1),
            "prev_pane": lambda *_: self.cycle_pane(-1),
            "zoom": lambda *_: self.toggle_zoom(),
            "escape": lambda *_: self.escape(),
            "run": lambda *_: self.action_run(),
            "cancel": lambda *_: self.action_cancel(),
            "approve": lambda *_: self.action_approve(),
            "reject": lambda _, note: self.action_reject(note or ""),
            "chat": lambda *_: self.open_chat(),
            "console": lambda _, arg: self.open_console(arg),
            "setup": lambda *_: self.prefill_console(SETUP_REQUEST),
            "comment": lambda _, text: self.action_comment(text or ""),
            "new_task": lambda _, title: self.action_new_task(title or ""),
            "close_task": lambda *_: self.action_close_task(),
            "search": lambda *_: self.open_search(),
            "search_down": lambda *_: self.board.move_task(1),
            "search_up": lambda *_: self.board.move_task(-1),
            "filter": lambda _, text: self.set_filter_text(text or ""),
            "stage_design": lambda *_: self.set_filter_stage("design"),
            "stage_build": lambda *_: self.set_filter_stage("build"),
            "stage_verify": lambda *_: self.set_filter_stage("verify"),
            "stage_all": lambda *_: self.set_filter_stage(None),
            "insert": lambda *_: self.enter_insert(),
            "append": lambda *_: self.enter_insert(self.chat_input.append),
            "insert_line_start": lambda *_: self.enter_insert(
                self.chat_input.insert_line_start
            ),
            "append_line_end": lambda *_: self.enter_insert(
                self.chat_input.append_line_end
            ),
            "open_line": lambda *_: self.enter_insert(self.chat_input.open_line),
            "send": lambda *_: self.send_chat(),
            "interrupt": lambda *_: self.interrupt_chat(),
            "copy_id": lambda *_: self.copy_task_part("ID", lambda i: i.identifier),
            "copy_url": lambda *_: self.copy_task_part("link", lambda i: i.url),
            "copy_branch": lambda *_: self.copy_build_part("branch", branch_of),
            "copy_commit": lambda *_: self.copy_build_part(
                "commit commands", commands_of
            ),
            "open_linear": lambda *_: self.open_in_linear(),
            "yank_reply": lambda *_: self.yank_reply(),
            "finalize": lambda *_: self.finalize_chat(),
            "post": lambda *_: self.post_final(),
            "cursor_left": lambda count, _: self.chat_input.left(count),
            "cursor_right": lambda count, _: self.chat_input.right(count),
            "word_next": lambda count, _: self.chat_input.move(
                vim.next_word_start, count
            ),
            "word_back": lambda count, _: self.chat_input.move(
                vim.prev_word_start, count
            ),
            "word_end": lambda count, _: self.chat_input.move(vim.word_end, count),
            "line_start": lambda *_: self.chat_input.line_start(),
            "line_end": lambda *_: self.chat_input.line_end(),
            "delete_word": lambda count, _: self.chat_input.delete_to(
                vim.delete_word_end, count
            ),
            "change_word": lambda count, _: self.enter_insert(
                partial(self.chat_input.delete_to, vim.change_word_end, count)
            ),
            "delete_line": lambda count, _: self.chat_input.delete_lines(count),
            "delete_inner_word": lambda *_: self.chat_input.delete_object(
                vim.inner_word
            ),
            "delete_a_word": lambda *_: self.chat_input.delete_object(vim.a_word),
            "change_inner_word": lambda *_: self.enter_insert(
                partial(self.chat_input.delete_object, vim.inner_word, change=True)
            ),
            "change_a_word": lambda *_: self.enter_insert(
                partial(self.chat_input.delete_object, vim.a_word, change=True)
            ),
            "paste": lambda *_: self.chat_input.paste(),
            "undo": lambda *_: self.chat_input.undo(),
            "close_chat": lambda *_: self.close_chat(),
            "refresh": lambda *_: self.action_refresh(),
            "command_line": lambda *_: self.open_command_line(),
            "help": lambda *_: self.open_help(),
            # Queued after the question's deferred focus, so the view saves your pane.
            "quit": lambda *_: self.call_later(self.exit),
        }
        check_handlers(COMMANDS, self.handlers)
        self.console_questions: deque[tuple[str, str, asyncio.Future[bool]]] = deque()
        self._key_timers: list[Timer] = []
        self._which_key_options: tuple[Option, ...] = ()
        self._return_pane = BOARD
        self._filter_before = Filter()
        self._pane: str | None = None
        self.zoomed = False
        self.narrow = False
        # The open build chat's generation, task and worktree tree when it opened.
        self._chat_tree: tuple[int, str, str] | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="panes"):
            yield Board(self.store, id=BOARD)
            with Vertical(id="right"):
                yield Detail(self.store, self.workflow.project, self.key_for, id=DETAIL)
                yield self.chat_dock
        yield WhichKey()
        yield ToastBar()
        with Vertical(id="status"):
            yield StatusLine(self.store)
            yield CommandLine()

    @property
    def question(self) -> QuestionDialog | None:
        return self.screen if isinstance(self.screen, QuestionDialog) else None

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None:
        """One toast at a time, timed by its kind; a message says it all, without a title."""
        self.query_one(ToastBar).show(message, severity)

    @property
    def board(self) -> Board:
        return self.query_one(Board)

    @property
    def detail(self) -> Detail:
        return self.query_one(Detail)

    @property
    def chat_input(self) -> ChatInput:
        return self.chat_dock.input

    async def on_unmount(self) -> None:
        opened = self.take_chat_tree()
        session = self.chat_dock.hide()
        if session:
            await session.close()
        if opened:
            # Nowhere left to show a failure; approve still refuses the edits.
            with contextlib.suppress(LinearError, WorktreeError):
                await self.record_chat_edits(*opened)
        await close_client()

    def on_mount(self) -> None:
        self.board.border_title = self.folder
        self.store.subscribe(self.on_store)
        for error in self.keymap_errors:
            self.notify(error, severity="warning")
        self.narrow = self.size.width < NARROW_WIDTH
        self.restore_view()
        self.apply_zoom()
        self.load_cache()
        self.action_refresh()
        # On a widget, not the app: an app timer outlives the widgets at shutdown.
        self.board.set_interval(VIEW_SAVE_INTERVAL, self.save_view)
        self.poll_jobs()
        self.board.set_interval(JOB_POLL_INTERVAL, self.poll_jobs)

    def exit(self, *args, **kwargs) -> None:
        self.save_view()
        super().exit(*args, **kwargs)

    def restore_view(self) -> None:
        view = load_view(self.view_folder)
        self.saved_view = view
        # Focus lands later, and a key pressed first can take it, so the layout cannot wait for it.
        self._pane = BOARD
        if view is None:
            self.board.focus()
            return
        self.store.set_filter(Filter(stage=view.stage_filter))
        self.board.restore(
            view.selected, view.board_line, view.folded, DONE in view.open_closed
        )
        self.detail.restore(view.selected, view.tab, view.detail_scroll)
        if view.pane == DETAIL:
            self._pane = DETAIL
        self.focus_pane(self._pane)

    def current_view(self) -> View:
        board, detail = self.board, self.detail
        return View(
            selected=self.store.selected,
            board_line=board.cursor - round(board.scroll_y),
            folded=tuple(sorted(board.folded)),
            open_closed=(DONE,) if board.done_open else (),
            tab=detail.tab,
            detail_scroll=detail.scroll_position,
            pane=self.focused_pane() or BOARD,
            stage_filter=self.store.filter.stage,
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
        # Under the kitty keyboard protocol Ctrl-[ is its own key, not Escape as in vim.
        if isinstance(event, events.Key) and event.key == CTRL_BRACKET:
            event = events.Key("escape", "\x1b")
        # Sees every key before bindings and the focused widget; other modal screens keep their own keys.
        if isinstance(event, events.Key) and not event.is_forwarded:
            question = self.question
            if question or not isinstance(self.screen, ModalScreen):
                toasts = self.query_one(ToastBar)
                if toasts.sticky:
                    toasts.hide()
                if question.take_key(event) if question else self.handle_key(event):
                    self.app_focus = True
                    event.stop()
                    event.prevent_default()
                    return
        if isinstance(event, events.MouseEvent) and self.hits_removed_widget(event):
            return
        await super().on_event(event)

    def hits_removed_widget(self, event: events.MouseEvent) -> bool:
        """Textual keeps a removed widget on the screen map until the next redraw, and
        a click on it crashes, as on a toast that just went away. Remove once fixed:
        https://github.com/Textualize/textual/issues/6643
        """
        widget, _ = self.screen.get_widget_and_offset_at(event.x, event.y)
        return widget is not None and not widget.is_attached

    def handle_key(self, event: events.Key) -> bool:
        was_line = self.keys.mode in (Mode.COMMAND, Mode.SEARCH)
        was_search = self.keys.mode is Mode.SEARCH
        was_insert = self.keys.mode is Mode.INSERT
        result = self.keys.feed(
            from_key(event.key, event.character), self.focused_pane()
        )
        if was_line and self.keys.mode is Mode.NORMAL:
            if was_search:
                self.store.set_filter(self._filter_before)
            self.close_command_line()
        if was_insert and self.keys.mode is Mode.NORMAL:
            self.chat_input.set_insert(False)
        self.stop_key_timers()
        which_key = self.query_one(WhichKey)
        if isinstance(result, Pending):
            self._which_key_options = result.options
            if which_key.display:
                self.show_which_key()
            else:
                # On the widget, not the app: an app timer outlives the widgets at shutdown.
                self._key_timers.append(
                    which_key.set_timer(WHICH_KEY_DELAY, self.show_which_key)
                )
        else:
            which_key.hide()
        if self.keys.pending:
            self._key_timers.append(
                which_key.set_timer(PENDING_TIMEOUT, self.cancel_pending_keys)
            )
        if isinstance(result, Run):
            self.dispatch(self.commands[result.command], result.count)
        elif isinstance(result, Unbound):
            self.notify(self.unbound_reason(result), severity="warning")
        self.refresh_status_line()
        self.show_console_question()
        return not isinstance(result, PassThrough)

    def unbound_reason(self, unbound: Unbound) -> str:
        if unbound.panes:
            where = " and the ".join(PANE_NAMES[pane] for pane in unbound.panes)
            return f"{unbound.keys} works in the {where}"
        help_key = self.key_for("help")
        hint = f": {help_key} lists every key" if help_key else ""
        return f"{unbound.keys} does nothing{hint}"

    def key_for(self, command: str) -> str | None:
        """The first key bound to `command`, as help shows it."""
        for binding in self.keys.bindings:
            if binding.command == command and binding.sequences:
                return display(binding.sequences[0])
        return None

    def context(self) -> Context:
        return self.context_for(self.highlighted_issue())

    def context_for(self, issue: Issue | None) -> Context:
        dock = self.chat_dock
        return Context(
            issue=issue,
            repo=self.repo,
            workflow=self.workflow,
            jobs=self.store.busy,
            chat=dock.identifier,
            final_stage=dock.stage if dock.final else None,
            console=dock.console,
            steering=dock.steering,
            finishing=frozenset(self.finishing),
        )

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
            self.notify(problem, severity="warning")
            return
        if command.confirm and not answered:
            self.ask(command, context, count, arg)
            return
        self.handlers[command.id](count, arg)

    def ask(
        self, command: Command, context: Context, count: int | None, arg: str | None
    ) -> None:
        assert command.confirm is not None
        issue = context.issue
        question = Question(command, issue.identifier if issue else None, count, arg)
        wants_note = bool(command.arg) and arg is None
        self.open_question(
            command.description.capitalize(),
            command.confirm(context, None if wants_note else arg),
            wants_note,
            partial(self.answered, question),
        )

    def open_question(
        self,
        title: str,
        text: str,
        wants_note: bool,
        on_answer: Callable[[str | None], None],
    ) -> None:
        self.keys.enter(Mode.CONFIRM)
        self.push_screen(QuestionDialog(title, text, wants_note), on_answer)
        self.refresh_status_line()

    def close_question(self) -> None:
        self.keys.enter(Mode.NORMAL)
        self.refresh_status_line()

    def answered(self, question: Question, reply: str | None) -> None:
        self.close_question()
        self.call_later(self.show_console_question)
        if reply is None:
            self.notify(CANCELLED)
            return
        issue = self.highlighted_issue()
        if (issue.identifier if issue else None) != question.identifier:
            self.notify(
                f"The selected task changed. {CANCELLED}",
                severity="warning",
            )
            return
        self.dispatch(
            question.command, question.count, reply or question.arg, answered=True
        )

    def open_help(self) -> None:
        self.keys.enter(Mode.HELP)
        self.refresh_status_line()
        bindings = self.keys.bindings
        screen = HelpScreen(
            help_sections(COMMANDS, bindings), footer(bindings, self.keymap_path)
        )
        self.push_screen(screen, lambda _: self.closed_help())

    def closed_help(self) -> None:
        self.keys.enter(Mode.NORMAL)
        self.refresh_status_line()
        self.call_later(self.show_console_question)

    def show_which_key(self) -> None:
        if not self.keys.has_prefix:
            return
        # Both sit at the bottom: the keys you are typing come first.
        self.query_one(ToastBar).hide()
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
        self.query_one(StatusLine).display = False
        self.query_one(CommandLine).open()

    def close_command_line(self, restore_focus: bool = True) -> None:
        command_line = self.query_one(CommandLine)
        if not command_line.is_open:
            return
        command_line.close()
        self.query_one(StatusLine).display = True
        self.keys.enter(Mode.NORMAL)
        if restore_focus:
            self.focus_pane(self._return_pane)
        self.refresh_status_line()

    def open_search(self) -> None:
        self._return_pane = self.focused_pane() or BOARD
        self._filter_before = self.store.filter
        self.keys.enter(Mode.SEARCH)
        self.query_one(StatusLine).display = False
        self.query_one(CommandLine).open("/", self.store.filter.text)

    @on(Input.Changed, "CommandLine Input")
    def search_as_you_type(self, event: Input.Changed) -> None:
        event.stop()
        if self.keys.mode is Mode.SEARCH:
            self.set_filter_text(event.value)

    def set_filter_text(self, text: str) -> None:
        self.store.set_filter(replace(self.store.filter, text=text.strip()))

    def set_filter_stage(self, stage: str | None) -> None:
        self.store.set_filter(replace(self.store.filter, stage=stage))

    @on(Input.Submitted, "CommandLine Input")
    def run_command_line(self, event: Input.Submitted) -> None:
        event.stop()
        if self.keys.mode is Mode.SEARCH:
            self._return_pane = BOARD
            self.close_command_line()
            return
        self.close_command_line()
        if not event.value.strip():
            return
        try:
            command, arg = resolve(COMMANDS, event.value)
        except CommandLineError as error:
            self.notify(str(error), severity="error")
            return
        # After the focus is back where it was, as what a command does depends on the pane.
        self.call_later(self.dispatch, command, None, arg)

    def cancel_pending_keys(self) -> None:
        self.stop_key_timers()
        self.keys.reset()
        self.query_one(WhichKey).hide()
        self.refresh_status_line()

    def stop_key_timers(self) -> None:
        for timer in self._key_timers:
            timer.stop()
        self._key_timers.clear()

    def refresh_status_line(self) -> None:
        dock = self.chat_dock
        if self.focused_pane() == CHAT and dock.is_open:
            subject = "console" if dock.console else dock.identifier or ""
        else:
            issue = self.highlighted_issue()
            subject = issue.identifier if issue else ""
        self.query_one(StatusLine).show_state(
            self.keys.mode.value, subject, self.keys.pending
        )

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        # Shutting down removes the widgets, and focus moves as each one goes.
        if not self.is_running:
            return
        command_line = self.query_one(CommandLine)
        if command_line.is_open and event.widget not in command_line.query(Input):
            self.close_command_line(restore_focus=False)
        # Where the focus is now, not where this event says it went: a command
        # from the `:` line may have focused the chat since the line gave focus back.
        if self.keys.mode is Mode.INSERT and self.focused is not self.chat_input:
            self.leave_insert()
        pane = self.focused_pane()
        if pane is not None and pane != self._pane:
            self._pane = pane
            self.zoomed = False
            self.apply_zoom()
        self.refresh_status_line()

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
        if pane != BOARD:
            self.show_workspace(pane)
        self.pane_target(pane).focus()

    def show_workspace(self, pane: str) -> None:
        """The right side shows the task or the open chat, never both."""
        chat = pane == CHAT and self.chat_dock.is_open
        self.detail.display = not chat
        self.chat_dock.display = chat

    def open_panes(self) -> tuple[str, ...]:
        return PANES if self.chat_dock.is_open else (BOARD, DETAIL)

    def cycle_pane(self, step: int) -> None:
        panes = self.open_panes()
        current = self.focused_pane()
        position = panes.index(current) if current in panes else -1
        self.focus_pane(panes[(position + step) % len(panes)])

    def toggle_zoom(self) -> None:
        if self.narrow:
            self.notify("The window is narrow: one pane shows at a time already")
            return
        self.zoomed = not self.zoomed
        self.apply_zoom()

    def apply_zoom(self) -> None:
        pane = self._pane
        # The workspace, even while a dialog or help sits over it.
        screen = self.default_screen
        if pane is not None and (self.zoomed or self.narrow):
            screen.maximize(self.query_one(f"#{pane}"), container=False)
        else:
            screen.minimize()
        self.refresh_status_line()

    def escape(self) -> None:
        board_filter = self.store.filter
        if self.zoomed:
            self.zoomed = False
            self.apply_zoom()
        elif self.focused_pane() != BOARD:
            self.focus_pane(BOARD)
        elif board_filter.words:
            self.set_filter_text("")
        elif board_filter.stage is not None:
            self.set_filter_stage(None)

    def open_row(self) -> None:
        if isinstance(self.board.row, TaskRow):
            self.focus_pane(DETAIL)
        else:
            self.board.toggle_fold()

    def fold(self) -> None:
        """za folds the group in the task list, or the section in the workspace."""
        pane = self.focused_pane()
        if pane == BOARD:
            self.board.toggle_fold()
            return
        self.warn(self.detail.toggle_section() if pane == DETAIL else NO_FOLDS)

    def fold_all(self, fold: bool) -> None:
        pane = self.focused_pane()
        if pane == BOARD:
            self.board.fold_all(fold)
            return
        self.warn(self.detail.fold_all(not fold) if pane == DETAIL else NO_FOLDS)

    def warn(self, problem: str | None) -> None:
        if problem:
            self.notify(problem, severity="warning")

    def show_tab(self, tab: int) -> None:
        self.detail.show_tab(tab)
        self.focus_pane(DETAIL)

    def next_decision(self, direction: int) -> None:
        if self.board.next_needing(direction):
            self.focus_pane(DETAIL)
        elif self.store.filter.active:
            self.notify("Nothing that matches the filter needs you")
        else:
            self.notify("Nothing needs you right now")

    def scroller(self, pane: str) -> Widget:
        if pane == CHAT:
            return self.chat_dock.log
        return self.detail.body if pane == DETAIL else self.board

    def move(self, delta: int) -> None:
        pane = self.focused_pane()
        if pane == BOARD:
            self.board.move(delta)
        elif pane == DETAIL and self.detail.has_sections:
            # Past the first or last section, the body scrolls to show the rest.
            if not self.detail.decide.move(delta):
                self.detail.body.scroll_relative(y=delta, animate=False)
        elif pane is not None:
            self.scroller(pane).scroll_relative(y=delta, animate=False)

    def jump(self, line: int | None, end: bool) -> None:
        pane = self.focused_pane()
        if pane == BOARD:
            last = len(self.board.rows) - 1
            self.board.move_to(line - 1 if line else (last if end else 0))
        elif pane == DETAIL and self.detail.has_sections and not line:
            self.detail.decide.move_to(-1 if end else 0)
            body = self.detail.body
            if end:
                body.scroll_end(animate=False)
            else:
                body.scroll_home(animate=False)
        elif pane is not None:
            body = self.scroller(pane)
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
        height = self.scroller(pane).scrollable_content_region.height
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

    def action_comment(self, text: str) -> None:
        issue = self.highlighted_issue()
        if issue and text:
            self.run_worker(self.comment_issue(issue, text), exclusive=True)

    def action_new_task(self, title: str) -> None:
        if title:
            self.run_worker(self.linear_action(self.created(title)), exclusive=True)

    def action_close_task(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            # Its own group: closing may wait for an agent to stop.
            self.run_worker(
                self.linear_action(self.closed(issue)),
                group=f"close-{issue.identifier}",
                exclusive=True,
            )

    def action_run(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            self.run_worker(
                self.run_agent(issue),
                group=f"agent-{issue.identifier}",
                exit_on_error=False,
            )

    async def run_agent(self, issue: Issue) -> None:
        try:
            done, warning = await self.ran(issue)
        except (StepError, JobControlError) as error:
            self.notify(str(error), severity="error")
            return
        if warning:
            self.notify(f"{done}. {warning}", severity="warning")
        else:
            self.notify(done)

    async def ran(self, issue: Issue) -> tuple[str, str | None]:
        """Take the steps `s` asked about on `issue`.

        Returns what they did, and a warning from starting the agent.
        """
        steps = run_steps(self.context_for(issue))
        identifier = issue.identifier
        dock = self.chat_dock
        final = dock.final if dock.identifier == identifier else None
        warning: str | None = None
        self.finishing.add(identifier)
        try:
            for number, step in enumerate(steps, 1):
                if len(steps) > 1:
                    self.note_step(
                        identifier, f"Step {number} of {len(steps)}: {step.text}"
                    )
                try:
                    match step.id:
                        case "write":
                            final = await self.write_final()
                        case "post":
                            assert final is not None
                            await self.handed_off(identifier, issue.stage, final)
                        case "approve":
                            issue = await self.approved_gate(identifier)
                        case "close_chat":
                            if dock.identifier == identifier:
                                self.close_chat()
                        case "start":
                            warning = await self.started(issue)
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
            self.finishing.discard(identifier)
        if len(steps) == 1:
            done = f"Started the {issue.stage} agent on {identifier}"
        else:
            done = f"{identifier}: {', '.join(step.done for step in steps)}"
        return done, warning

    def note_step(self, identifier: str, text: str) -> None:
        if self.chat_dock.identifier == identifier:
            self.chat_dock.note(text)

    async def write_final(self) -> str:
        """Ask the open chat for its final version, and check it."""
        dock = self.chat_dock
        problem = dock.problem()
        if problem or dock.session is None:
            raise StepError(problem or "")
        if dock.busy:
            raise StepError(
                "The chat is still answering: wait, or stop it with Esc, "
                "then press s again"
            )
        session, stage = dock.session, dock.stage
        waiter: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._final_waiter = (dock.generation, waiter)
        dock.finalizing = True
        dock.final = None
        try:
            await session.send(final_prompt(stage))
            dock.refresh_header()
            reply = await waiter
        except ChatError:
            if dock.session is session:
                dock.finalizing = False
            raise
        finally:
            self._final_waiter = None
        if reply is None:
            raise StepError("The chat stopped before it wrote the final: press s again")
        if missing := final_problem(stage, reply):
            raise StepError(
                f"The reply is missing {missing}: ask the chat for it, "
                "then press s again"
            )
        dock.final = reply
        return reply

    async def approved_gate(self, identifier: str) -> Issue:
        """Approve the stage as Linear has it now; returns the task at the next one."""
        issue = self.store.issues.get(identifier)
        if issue is None:
            raise StepError(f"{identifier} is no longer on the board")
        await self.approved(issue)
        next_stage = STAGES[STAGES.index(issue.stage) + 1]
        moved = self.store.issues.get(identifier)
        if moved is None or moved.stage != next_stage:
            raise StepError(
                f"Linear does not show {identifier} in {next_stage} yet: refresh with "
                f"R, then press s to start the {role_of(next_stage)}"
            )
        return moved

    async def started(self, issue: Issue) -> str | None:
        """Start the stage agent; returns a warning to show, if any."""
        # `s` is refused without a repo, so it is set here.
        assert self.repo is not None
        warning = await start_job(self.jobs_root, self.repo, issue)
        self.poll_jobs()
        return warning

    def action_cancel(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            self.run_worker(
                self.stop_agent(issue.identifier, "cancelled"),
                group=f"agent-{issue.identifier}",
                exit_on_error=False,
            )

    async def stop_agent(self, identifier: str, reason: str) -> None:
        try:
            self.notify(await self.stopped(identifier, reason))
        except JobControlError as error:
            self.notify(str(error), severity="error")

    async def stopped(self, identifier: str, reason: str) -> str:
        self.stopping.add(identifier)
        try:
            await cancel_job(self.jobs_root, identifier, reason)
        except JobControlError:
            self.stopping.discard(identifier)
            raise
        return f"Stopping the agent on {identifier}: {reason}"

    async def until_stopped(self, identifier: str) -> None:
        """Wait for the job to end, so nothing it records lands after you."""
        try:
            async with asyncio.timeout(STOP_WAIT_SECONDS):
                while identifier in self.store.busy:
                    self.poll_jobs()
                    await asyncio.sleep(STOP_POLL_SECONDS)
        except TimeoutError:
            raise JobControlError(
                f"The agent on {identifier} did not stop within "
                f"{STOP_WAIT_SECONDS:.0f}s, so {identifier} was not closed"
            ) from None

    def poll_jobs(self) -> None:
        if not self.polling:
            self.polling = True
            self.run_worker(self.load_jobs(), group="jobs", exit_on_error=False)

    async def load_jobs(self) -> None:
        # One poll at a time, or two could announce the same ending.
        try:
            jobs = await self.settle_deaths(
                await read_jobs(self.jobs_root, self.stall_minutes)
            )
            self.store.set_jobs(jobs)
            await self.follow_log()
            await self.end_steering(jobs)
            self.stopping &= {i for i, job in jobs.items() if job.active}
            await self.reconcile(jobs)
            await self.announce(jobs)
        except JobControlError as error:
            if not self.poll_warned:
                self.poll_warned = True
                self.notify(str(error), severity="error")
        finally:
            self.polling = False

    async def settle_deaths(self, jobs: dict[str, Job]) -> dict[str, Job]:
        """A dead job cannot record its own ending, so the TUI does, once."""
        settled = dict(jobs)
        for identifier, job in jobs.items():
            if job.error == DIED and job.state.state != "failed":
                settled[identifier] = dead = await settle_death(self.jobs_root, job)
                self.run_worker(
                    self.record_death(dead),
                    group=f"agent-{identifier}",
                    exit_on_error=False,
                )
        return settled

    async def record_death(self, job: Job) -> None:
        identifier = job.state.identifier
        try:
            await record_stop(
                self.api_key, self.workflow, identifier, stop_note(job.state, DIED)
            )
        except LinearError as error:
            self.notify(
                f"Could not record in Linear that the agent on {identifier} died: {error}",
                severity="error",
            )
            return
        self.run_worker(self.load_issues(), group="issues", exclusive=True)
        issue = self.store.issues.get(identifier)
        if issue:
            self.reload_comments(issue, group=f"comments-{identifier}")

    async def reconcile(self, jobs: dict[str, Job]) -> None:
        # Cached issues can be hours old, so only Linear's answer may stop a job.
        if self.store.sync.source != "live":
            return
        for identifier, job in jobs.items():
            if identifier in self.stopping:
                continue
            if not superseded(job, self.store.issues.get(identifier)):
                continue
            # The board refreshes only after your own actions, so a task changed
            # elsewhere looks moved on: ask Linear before stopping its job.
            try:
                issue = await fetch_issue(self.api_key, identifier)
            except LinearError:
                continue
            if reason := superseded(job, issue):
                await self.stop_agent(identifier, reason)
            else:
                self.run_worker(self.load_issues(), group="issues", exclusive=True)

    async def announce(self, jobs: dict[str, Job]) -> None:
        """Tell once how each job ended, including jobs that ended while the TUI was closed."""
        for identifier, job in jobs.items():
            finished_at = job.state.finished_at
            if finished_at is None or self.notified.get(identifier) == finished_at:
                continue
            told = await asyncio.to_thread(
                job_files.load_notified, self.jobs_root, identifier
            )
            self.notified[identifier] = finished_at
            if told == finished_at:
                continue
            self.write_file(
                partial(
                    job_files.save_notified, self.jobs_root, identifier, finished_at
                )
            )
            self.notify_ended(job)
            issue = self.store.issues.get(identifier)
            self.run_worker(self.load_issues(), group="issues", exclusive=True)
            if issue:
                self.reload_comments(issue, group=f"comments-{identifier}")

    def notify_ended(self, job: Job) -> None:
        state = job.state
        cost = f" (${state.cost_usd:.2f})" if state.cost_usd is not None else ""
        role = role_of(state.stage)
        opens = f" · {key} to open" if (key := self.key_for("next_decision")) else ""
        if job.status == "done":
            self.notify(f"{state.identifier} {state.stage} ready{cost}{opens}")
        elif (job.error or "").startswith(STOPPED):
            self.notify(f"The {role} on {state.identifier} stopped: {job.error}{cost}")
        else:
            self.notify(
                f"The {role} on {state.identifier} {job.error}{cost}{opens}",
                severity="error",
            )

    def open_chat(self) -> None:
        issue = self.highlighted_issue()
        if issue is None:
            return
        steering = issue.identifier in self.store.busy
        if not steering and not has_stage_chat(issue):
            self.ask_console_about(issue)
            return
        dock = self.chat_dock
        if dock.identifier == issue.identifier:
            self.focus_pane(CHAT)
            return
        if dock.busy:
            self.notify(
                f"{dock.name.capitalize()} is still answering: "
                "stop it with Esc in the chat, or wait",
                severity="warning",
            )
            return
        self.close_chat()
        generation = dock.show(issue, steering)
        self.focus_pane(CHAT)
        self.enter_insert()
        start = self.start_steering if steering else self.start_chat
        self.run_worker(start(issue, generation), group="chat", exit_on_error=False)

    def ask_console_about(self, issue: Issue) -> None:
        """Open the console with a message about `issue` started, to finish and send."""
        self.prefill_console(f"About {issue.identifier}: ")

    def prefill_console(self, text: str) -> None:
        """Open the console with `text` in its input, to change and send.

        A message you already started there is kept.
        """
        self.open_console(None)
        field = self.chat_input
        if not self.chat_dock.console or field.text.strip():
            return
        field.text = text
        field.go(len(field.text))
        self.enter_insert()

    def open_console(self, arg: str | None) -> None:
        if arg not in (None, "new"):
            self.notify(
                f"Not a console option: {arg} (try :console new)", severity="warning"
            )
            return
        fresh = arg == "new"
        dock = self.chat_dock
        if dock.console and not fresh:
            self.focus_pane(CHAT)
            return
        if dock.busy:
            self.notify(
                f"{dock.name.capitalize()} is still answering: "
                "stop it with Esc in the chat, or wait",
                severity="warning",
            )
            return
        self.close_chat()
        generation = dock.show(None)
        self.focus_pane(CHAT)
        self.enter_insert()
        self.run_worker(
            self.start_console(generation, fresh), group="chat", exit_on_error=False
        )

    async def start_console(self, generation: int, fresh: bool) -> None:
        dock = self.chat_dock
        # `C` is refused without a repo, so it is set here.
        assert self.repo is not None
        tools = console_tools(ConsoleHost(self), self.commands, self.repo, self.api_key)
        try:
            session = await open_console(
                self.jobs_root,
                self.workflow.project,
                self.repo,
                tools,
                partial(dock.deliver, generation),
                fresh,
                self.chat_budget_usd,
            )
        except ChatError as error:
            dock.failed(generation, str(error))
            return
        if not dock.attach(generation, session):
            await session.close()

    async def ask_console(self, title: str, question: str) -> bool:
        """A console write waits here for the user's yes, like a key's confirm."""
        answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.console_questions.append((title, question, answer))
        if not self.show_console_question():
            self.chat_dock.note(
                "Waiting for your answer: press Esc to see the question"
            )
        return await answer

    def show_console_question(self) -> bool:
        """Show the next waiting question, unless typing, help or a dialog has the keys."""
        if (
            not self.console_questions
            or self.keys.mode is not Mode.NORMAL
            or isinstance(self.screen, ModalScreen)
        ):
            return False
        title, question, answer = self.console_questions.popleft()
        self.open_question(
            title, question, False, partial(self.console_answered, answer)
        )
        return True

    def console_answered(self, answer: asyncio.Future[bool], reply: str | None) -> None:
        self.close_question()
        if not answer.done():
            answer.set_result(reply is not None)
        if reply is None:
            self.notify(CANCELLED)
        self.show_console_question()

    def drop_console_questions(self) -> None:
        while self.console_questions:
            _, _, answer = self.console_questions.popleft()
            if not answer.done():
                answer.set_result(False)

    async def start_chat(self, issue: Issue, generation: int) -> None:
        dock = self.chat_dock
        # `c` is refused without a repo, so it is set here.
        assert self.repo is not None
        job = self.store.jobs.get(issue.identifier)
        try:
            comments = self.store.comments.get(issue.identifier)
            if comments is None:
                comments = tuple(await self.fetch_comments(issue))
            session = await open_task_chat(
                self.jobs_root,
                self.repo,
                issue,
                comments,
                job.state if job else None,
                partial(dock.deliver, generation),
                self.chat_budget_usd,
            )
            # Before the chat can edit anything, so closing it knows what it changed.
            if issue.stage == "build":
                worktree = await ensure_worktree(self.repo, issue.identifier)
                tree = await worktree_tree(worktree.path)
        except (ChatError, WorktreeError, LinearError) as error:
            dock.failed(generation, str(error))
            return
        if not dock.attach(generation, session):
            await session.close()
            return
        if issue.stage == "build":
            self._chat_tree = (generation, issue.identifier, tree)

    async def start_steering(self, issue: Issue, generation: int) -> None:
        dock = self.chat_dock
        session = JobSteer(
            self.jobs_root,
            issue.identifier,
            issue.stage,
            partial(dock.deliver, generation),
        )
        if dock.attach(generation, session):
            await session.start()

    async def end_steering(self, jobs: Mapping[str, Job]) -> None:
        dock = self.chat_dock
        session = dock.session
        if isinstance(session, JobSteer) and dock.identifier:
            job = jobs.get(dock.identifier)
            if job is None or not job.active:
                await session.finish(job)
                dock.refresh_header()

    def close_chat(self) -> None:
        dock = self.chat_dock
        if not dock.is_open:
            return
        in_chat = self.focused_pane() == CHAT
        if in_chat:
            self.focus_pane(DETAIL)
        if self.keys.mode is Mode.INSERT:
            self.leave_insert()
        if dock.console:
            self.drop_console_questions()
        if self._final_waiter and not self._final_waiter[1].done():
            self._final_waiter[1].set_result(None)
        opened = self.take_chat_tree()
        session = dock.hide()
        self.show_workspace(DETAIL)
        if session:
            self.run_worker(self.end_session(session, opened), exit_on_error=False)
        self.refresh_status_line()

    def take_chat_tree(self) -> tuple[str, str] | None:
        """The open build chat's task and starting tree, forgotten once taken."""
        opened, self._chat_tree = self._chat_tree, None
        if opened is None or opened[0] != self.chat_dock.generation:
            return None
        return opened[1], opened[2]

    async def end_session(
        self, session: DockSession, opened: tuple[str, str] | None = None
    ) -> None:
        busy = session.busy
        await session.close()
        if busy:
            self.notify("Closed the chat while it was answering: that reply stopped")
        if opened:
            try:
                if await self.record_chat_edits(*opened):
                    issue = self.store.issues[opened[0]]
                    self.reload_comments(issue, group=f"comments-{issue.identifier}")
            except (LinearError, WorktreeError) as error:
                self.notify(
                    f"Could not record the chat's edits on {opened[0]}: {error}",
                    severity="error",
                )

    async def record_chat_edits(self, identifier: str, opened_tree: str) -> bool:
        """Leave a trace on Linear of what a build chat changed and did not hand off."""
        issue = self.store.issues.get(identifier)
        if issue is None or self.repo is None:
            return False
        worktree = await ensure_worktree(self.repo, identifier)
        tree = await worktree_tree(worktree.path)
        if tree == opened_tree:
            return False
        handoff = latest_handoff(await self.fetch_comments(issue), "builder")
        handed_off = tree_of(handoff) if handoff else None
        if tree == handed_off:
            return False
        changes = "\n".join(await changes_between(worktree.path, handed_off, tree))
        await add_comment(
            self.api_key,
            issue,
            f"{OPERATOR_TAG} The build chat changed files that are in no handoff "
            f"(tree `{tree}`):\n\n```\n{changes}\n```\n\n"
            "Post them with Ctrl-s in the chat; approve refuses the build until then.",
        )
        return True

    def enter_insert(self, edit: Callable[[], None] | None = None) -> None:
        if edit:
            edit()
        self.keys.enter(Mode.INSERT)
        self.chat_input.set_insert(True)
        self.refresh_status_line()

    def leave_insert(self) -> None:
        self.keys.enter(Mode.NORMAL)
        self.chat_input.set_insert(False)
        self.refresh_status_line()

    def send_chat(self) -> None:
        dock, field = self.chat_dock, self.chat_input
        text = field.text
        if not text.strip():
            return
        problem = dock.problem()
        if problem or dock.session is None:
            self.notify(problem or "", severity="warning")
            return
        field.clear()
        dock.said(text)
        self.run_worker(
            self.send_message(dock.session, text),
            group="chat-send",
            exit_on_error=False,
        )

    async def send_message(self, session: DockSession, text: str) -> None:
        dock, field = self.chat_dock, self.chat_input
        try:
            await session.send(text)
        except ChatError as error:
            self.notify(str(error), severity="error")
            if dock.session is session and not field.text:
                field.text = text
            return
        dock.refresh_header()

    def interrupt_chat(self) -> None:
        session = self.chat_dock.session
        if session is None or not session.busy:
            self.escape()
            return
        self.chat_dock.stop_requested()
        self.run_worker(self.stop_reply(session), exit_on_error=False)

    async def stop_reply(self, session: DockSession) -> None:
        try:
            await session.interrupt()
        except ChatError as error:
            self.notify(str(error), severity="error")

    def finalize_chat(self) -> None:
        dock = self.chat_dock
        if dock.final:
            # Checked already and nothing sent since: no need to pay for it again.
            self.dispatch(self.commands["post"])
            return
        problem = dock.problem()
        if problem or dock.session is None:
            self.notify(problem or "", severity="warning")
            return
        if dock.busy:
            self.notify(
                "The chat is still answering: wait, or stop it with Esc",
                severity="warning",
            )
            return
        dock.asked_for_final()
        self.run_worker(
            self.ask_for_final(dock.session, final_prompt(dock.stage)),
            group="chat-send",
            exit_on_error=False,
        )

    async def ask_for_final(self, session: DockSession, prompt: str) -> None:
        try:
            await session.send(prompt)
        except ChatError as error:
            if self.chat_dock.session is session:
                self.chat_dock.finalizing = False
            self.notify(str(error), severity="error")
            return
        self.chat_dock.refresh_header()

    @on(ChatDock.Finalized)
    def check_final(self, message: ChatDock.Finalized) -> None:
        dock = self.chat_dock
        if message.generation != dock.generation:
            return
        waiting = self._final_waiter
        if waiting and waiting[0] == message.generation:
            if not waiting[1].done():
                waiting[1].set_result(message.reply)
            return
        if message.reply is None:
            return
        missing = final_problem(dock.stage, message.reply)
        if missing:
            dock.note(
                f"Not posted: the reply is missing {missing}. "
                "Ask for it, then press Ctrl-s again."
            )
            return
        dock.final = message.reply
        # Typing, help or the command line keep the keys: ask once they are done.
        if self.keys.mode is not Mode.NORMAL or isinstance(self.screen, ModalScreen):
            dock.note("Ready to post: press Ctrl-s in the chat")
            return
        self.dispatch(self.commands["post"])

    def post_final(self) -> None:
        dock = self.chat_dock
        if dock.identifier and dock.final:
            self.run_worker(
                self.post_handoff(dock.identifier, dock.stage, dock.final),
                group="post",
                exclusive=True,
                exit_on_error=False,
            )

    async def post_handoff(self, identifier: str, stage: str, final: str) -> None:
        try:
            await self.handed_off(identifier, stage, final)
        except StepError as error:
            self.notify(f"{error}. Nothing was posted.", severity="error")
            return
        except (WorktreeError, LinearError) as error:
            self.notify(str(error), severity="error")
            return
        role = "builder" if stage == "build" else "designer"
        self.notify(f"{identifier}: posted the {role} handoff from the chat")

    async def handed_off(self, identifier: str, stage: str, final: str) -> None:
        """Post the chat's final as the stage's handoff, which sets the gate."""
        issue = self.store.issues.get(identifier)
        problem = None
        if issue is None:
            problem = f"{identifier} is no longer on the board"
        elif issue.stage != stage:
            problem = f"{identifier} moved to {issue.stage} since the chat opened"
        elif identifier in self.store.busy:
            problem = f"{identifier} has an agent running"
        if problem or issue is None:
            raise StepError(problem)
        role = "builder" if stage == "build" else "designer"
        text = final
        if role == "builder":
            assert self.repo is not None
            worktree = await ensure_worktree(self.repo, identifier)
            try:
                text = await handoff_text(worktree, final)
            except NoChangesError as error:
                raise StepError(
                    f"{identifier}: the worktree has no uncommitted changes, "
                    "so there is no build to hand off"
                ) from error
        await finish_stage(self.api_key, self.workflow, issue, role, text)
        dock = self.chat_dock
        if dock.identifier == identifier and dock.final == final:
            dock.final = None
            dock.note(
                f"Posted as the {role} handoff. {identifier} is {self.workflow.gate}."
            )
        self.reload_comments(issue, group=f"comments-{identifier}")
        await self.load_issues()

    def yank_reply(self) -> None:
        reply = self.chat_dock.last_reply
        if not reply:
            self.notify("No reply to yank yet")
            return
        self.chat_input.register = (reply, False)
        self.copy_to_clipboard(reply)
        self.notify("Yanked the last reply")

    def copy_task_part(self, what: str, part: Callable[[Issue], str]) -> None:
        issue = self.highlighted_issue()
        # `available` refuses these without a task.
        assert issue is not None
        self.copy_to_clipboard(part(issue))
        self.notify(f"Copied the {what} of {issue.identifier}")

    def copy_build_part(self, what: str, part: Callable[[str], str | None]) -> None:
        issue = self.highlighted_issue()
        assert issue is not None
        comments = self.store.comments.get(issue.identifier)
        if comments is None:
            self.run_worker(
                self.copy_after_loading(issue, what, part),
                group=f"copy-{issue.identifier}",
                exclusive=True,
                exit_on_error=False,
            )
            return
        self.copy_from_handoff(issue, comments, what, part)

    async def copy_after_loading(
        self, issue: Issue, what: str, part: Callable[[str], str | None]
    ) -> None:
        try:
            comments = await self.fetch_comments(issue)
        except LinearError as error:
            self.notify(str(error), severity="error")
            return
        self.copy_from_handoff(issue, comments, what, part)

    def copy_from_handoff(
        self,
        issue: Issue,
        comments: Sequence[Comment],
        what: str,
        part: Callable[[str], str | None],
    ) -> None:
        handoff = latest_handoff(comments, "builder")
        if handoff is None:
            self.notify(f"{issue.identifier} has no build yet", severity="warning")
            return
        text = part(handoff)
        if text is None:
            self.notify(
                f"The build handoff on {issue.identifier} has no {what}",
                severity="warning",
            )
            return
        self.copy_to_clipboard(text)
        self.notify(f"Copied the {what} of {issue.identifier}")

    def open_in_linear(self) -> None:
        issue = self.highlighted_issue()
        assert issue is not None
        self.open_url(issue.url)
        self.notify(f"Opened {issue.identifier} in the browser")

    @on(ChatInput.EditorRequested)
    def edit_message(self) -> None:
        """Ctrl-g: write the message in $VISUAL or $EDITOR, as in a shell."""
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        field = self.chat_input
        with tempfile.NamedTemporaryFile(
            "w", suffix=".md", prefix="buildbananas-", delete=False, encoding="utf-8"
        ) as file:
            file.write(field.text)
        path = Path(file.name)
        try:
            with self.suspend():
                code = subprocess.run([*shlex.split(editor), str(path)]).returncode
            text = path.read_text(encoding="utf-8")
        except SuspendNotSupported:
            self.notify("This terminal cannot hand over to an editor", severity="error")
            return
        except (OSError, ValueError) as error:
            self.notify(f"Could not run {editor}: {error}", severity="error")
            return
        finally:
            path.unlink(missing_ok=True)
        if code != 0:
            self.notify(f"{editor} exited with {code}: the message is unchanged")
            return
        field.text = text.removesuffix("\n")
        field.go(len(field.text))

    def highlighted_issue(self) -> Issue | None:
        return self.store.selected_issue

    async def approve_issue(self, issue: Issue) -> None:
        await self.linear_action(self.approved(issue), decided=issue)

    async def reject_issue(self, issue: Issue, comment: str) -> None:
        await self.linear_action(self.rejected(issue, comment), decided=issue)

    async def comment_issue(self, issue: Issue, body: str) -> None:
        await self.linear_action(self.commented(issue, body))

    async def linear_action(
        self, action: Awaitable[str], decided: Issue | None = None
    ) -> None:
        """`decided` moves you on to the next task that needs you once it worked."""
        try:
            done = await action
        except (LinearError, WorktreeError, JobControlError) as error:
            self.notify(str(error), severity="error")
            return
        self.notify(done + (self.after_decision(decided) if decided else ""))

    async def approved(self, issue: Issue) -> str:
        if issue.stage in ("build", "verify"):
            await self.check_worktree(issue)
        moved = await approve(self.api_key, self.workflow, issue)
        await self.load_issues()
        if moved == self.workflow.done:
            return f"{issue.identifier} approved, now {moved}"
        return f"{issue.identifier} approved, now in {moved}"

    async def check_worktree(self, issue: Issue) -> None:
        """Approve passes only the code Linear describes, never later edits."""
        if not self.repo:
            raise WorktreeError(
                f"No repo is set, so the {issue.stage} of {issue.identifier} "
                "cannot be checked"
            )
        comments = await self.fetch_comments(issue)
        if issue.stage == "build":
            handoff = latest_handoff(comments, "builder")
            await check_handoff(self.repo, issue.identifier, handoff)
        else:
            handoff = latest_handoff(comments, "verifier")
            await check_handoff(self.repo, issue.identifier, handoff, VERIFIED_CHANGED)

    async def rejected(self, issue: Issue, comment: str) -> str:
        back = await reject(self.api_key, self.workflow, issue, comment)
        self.reload_comments(issue, group=f"comments-{issue.identifier}")
        await self.load_issues()
        return f"{issue.identifier} sent back to {back}"

    def after_decision(self, issue: Issue) -> str:
        """Move on to the next task that needs you, unless you already moved."""
        if self.store.selected != issue.identifier:
            return ""
        if self.board.next_needing(1, from_top=True):
            return f" · next: {self.store.selected}"
        return " · nothing else needs you"

    async def commented(self, issue: Issue, body: str) -> str:
        await add_comment(self.api_key, issue, body)
        self.reload_comments(issue, group=f"comments-{issue.identifier}")
        return f"Commented on {issue.identifier}"

    async def created(self, title: str) -> str:
        identifier = await create_issue(self.api_key, self.workflow, title)
        await self.load_issues()
        done = f"Created {identifier}: {title}"
        if identifier in self.store.issues and not self.board.reveal(identifier):
            return f"{done} (hidden by the filter)"
        return done

    async def closed(self, issue: Issue) -> str:
        identifier = issue.identifier
        self.finishing.add(identifier)
        try:
            if identifier in self.store.busy:
                self.notify(f"Stopping the agent on {identifier}, then closing it…")
                await self.stopped(identifier, "stopped to close the task")
                await self.until_stopped(identifier)
            await set_status(self.api_key, issue, self.workflow.canceled)
        finally:
            self.finishing.discard(identifier)
        if self.chat_dock.identifier == identifier:
            self.close_chat()
        await self.load_issues()
        return f"{identifier} closed ({self.workflow.canceled})"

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
                self.notify(str(error), severity="warning")

    async def load_issues(self) -> None:
        self.store.start_refresh()
        try:
            issues = await fetch_issues(
                self.api_key, self.workflow.project, self.workflow.team
            )
        except LinearError as error:
            self.store.end_refresh(str(error))
            self.notify(str(error), severity="error")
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
            self.refresh_status_line()
            issue = self.highlighted_issue()
            if issue:
                self.reload_comments(issue)
                self.run_worker(self.follow_log(), group="log", exclusive=True)

    async def follow_log(self) -> None:
        """Read what the selected task's job wrote since the last read."""
        async with self.log_lock:
            await self.read_log()

    async def read_log(self) -> None:
        issue = self.highlighted_issue()
        job = self.store.jobs.get(issue.identifier) if issue else None
        if issue is None or job is None:
            return
        identifier, started_at = issue.identifier, job.state.started_at
        read = self.log_read
        offset = read[2] if read and read[:2] == (identifier, started_at) else 0
        stamp = await asyncio.to_thread(
            job_files.events_stamp, self.jobs_root, identifier
        )
        # A file smaller than what was read is a new run's, even if its state
        # has not been read yet.
        restart = offset == 0 or (stamp is not None and stamp[0] < offset)
        if restart:
            offset = 0
        events, offset = await asyncio.to_thread(
            job_files.read_events, self.jobs_root, identifier, offset
        )
        # The selection may have moved on while the file was read.
        if self.store.selected != identifier:
            return
        self.log_read = (identifier, started_at, offset)
        self.store.add_log(identifier, started_at, events, restart=restart)

    async def load_discussion(self, issue: Issue) -> None:
        try:
            await self.fetch_comments(issue)
        except LinearError as error:
            if issue.identifier in self.store.comments:
                self.notify(
                    f"{issue.identifier}: could not refresh comments: {error}",
                    severity="warning",
                )
            else:
                self.detail.show_problem(issue.identifier, str(error))


def stopped_at(steps: tuple[Step, ...], number: int, error: Exception) -> str:
    step = steps[number - 1]
    reason = str(error).rstrip(".")
    text = f"Stopped at step {number} of {len(steps)} ({step.text}): {reason}"
    done = [s.done for s in steps[: number - 1]]
    return f"{text}. Done before it: {', '.join(done)}." if done else text
