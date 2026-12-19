import os
import shlex
import subprocess
import tempfile
from collections.abc import Callable, Sequence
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

from buildbananas.bananad.client import Client
from buildbananas.bananad.remote import Connect, RemoteError, RemoteProject
from buildbananas.core.build_report import branch_of, commands_of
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
    has_stage_chat,
    registry_problems,
    resolve,
)
from buildbananas.core.jobs import STOPPED, Job
from buildbananas.core.models import (
    Comment,
    Issue,
    latest_handoff,
    role_of,
)
from buildbananas.core.workflow import Workflow
from buildbananas.services.chat_service import (
    Cleared,
    Closed,
    FinalReady,
    Line,
    QuestionAsked,
    Unsent,
)
from buildbananas.services.console import (
    SETUP_REQUEST,
)
from buildbananas.services.tasks import Work
from buildbananas.state import view as view_files
from buildbananas.state.files import WriteError, project_folder
from buildbananas.state.store import (
    Event,
    Filter,
    JobChanged,
    JobEnded,
    Notice,
    SelectionChanged,
    TaskCreated,
)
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
CTRL_BRACKET = "ctrl+left_square_bracket"
PANE_TARGETS = {BOARD: "#board", DETAIL: "#detail-body", CHAT: "#chat-input"}

Handler = Callable[[int | None, str | None], None]
CANCELLED = "Nothing changed"
NO_FOLDS = "Nothing to fold in the chat"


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
        path: str,
        connect: Connect = Client.connect,
        keymap_path: Path | None = None,
        state_root: Path | None = None,
        folder: str = TITLE,
    ) -> None:
        """`path`: a folder in the repo whose project bananad shows."""
        super().__init__()
        self.register_theme(ROSE_PINE)
        self.theme = ROSE_PINE.name
        # The board is titled after the folder you work in, not the Linear project.
        self.folder = folder
        self.project = RemoteProject(path, connect, self.spawn)
        self.store = self.project.store
        self.chats = self.project.chats
        self.chat_dock = ChatDock(self.chats, id=CHAT)
        self.view_root = state_root or view_files.default_root()
        self.saved_view: View | None = None
        self.write_warned = False
        # Console text to put in the message box once the console has opened.
        self._prefill: str | None = None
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
        self._key_timers: list[Timer] = []
        self._which_key_options: tuple[Option, ...] = ()
        self._return_pane = BOARD
        self._filter_before = Filter()
        self._pane: str | None = None
        self.zoomed = False
        self.narrow = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="panes"):
            yield Board(self.store, id=BOARD)
            with Vertical(id="right"):
                yield Detail(self.store, self.key_for, id=DETAIL)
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
    def repo(self) -> str | None:
        return self.project.repo

    @property
    def workflow(self) -> Workflow:
        return self.store.workflow

    @property
    def view_folder(self) -> Path:
        return project_folder(self.view_root, self.workflow.project)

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
        # The chat stays open in bananad, for this or any other front end.
        await self.project.close()

    def on_mount(self) -> None:
        self.board.border_title = self.folder
        self.store.subscribe(self.on_store)
        self.chats.subscribe(self.on_chat)
        for error in self.keymap_errors:
            self.notify(error, severity="warning")
        self.narrow = self.size.width < NARROW_WIDTH
        self.apply_zoom()
        self.run_worker(self.connect(), group="bananad-start")

    async def connect(self) -> None:
        try:
            await self.project.open()
            # The view is the project's, and its rows come with the snapshot.
            self.restore_view()
            await self.project.follow()
        except RemoteError as error:
            self.exit(return_code=1, message=str(error))
            return
        self.action_refresh()
        # On a widget, not the app: an app timer outlives the widgets at shutdown.
        self.board.set_interval(VIEW_SAVE_INTERVAL, self.save_view)
        self.board.set_interval(JOB_POLL_INTERVAL, self.follow_log)

    def follow_log(self) -> None:
        self.spawn(self.project.follow_log, "log", exclusive=True, fatal=False)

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
            try:
                save_view(self.view_folder, view)
            except WriteError as error:
                # Saves are a convenience, so a failed one warns once and goes on.
                if not self.write_warned:
                    self.write_warned = True
                    self.notify(str(error), severity="warning")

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
        return self.project.context_for(issue)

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
        chats = self.chats
        if self.focused_pane() == CHAT and chats.is_open:
            subject = "console" if chats.console else chats.identifier or ""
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
        chat = pane == CHAT and self.chats.is_open
        self.detail.display = not chat
        self.chat_dock.display = chat

    def open_panes(self) -> tuple[str, ...]:
        return PANES if self.chats.is_open else (BOARD, DETAIL)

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
        self.project.refresh()
        issue = self.highlighted_issue()
        if issue:
            self.project.reload_comments(issue, "discussion")

    def action_approve(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            self.act("approve", issue, decided=True)

    def action_reject(self, note: str) -> None:
        issue = self.highlighted_issue()
        if issue and note:
            self.act("reject", issue, note, decided=True)

    def action_comment(self, text: str) -> None:
        issue = self.highlighted_issue()
        if issue and text:
            self.act("comment", issue, text)

    def action_new_task(self, title: str) -> None:
        if title:
            self.act("new_task", None, title)

    def action_close_task(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            # Its own group: closing may wait for an agent to stop.
            self.act("close_task", issue, group=f"close-{issue.identifier}")

    def action_run(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            self.act("run", issue, group=f"agent-{issue.identifier}")

    def action_cancel(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            self.act("cancel", issue, group=f"agent-{issue.identifier}")

    def act(
        self,
        command: str,
        issue: Issue | None,
        arg: str | None = None,
        *,
        decided: bool = False,
        group: str = "action",
    ) -> None:
        """Have bananad run `command`, which was asked about here.

        `decided` moves you on to the next task that needs you once it worked.
        """
        # Not exclusive: bananad runs each one, so each tells how it went.
        self.run_worker(
            self.acted(command, issue, arg, decided),
            group=group,
            exit_on_error=False,
        )

    async def acted(
        self, command: str, issue: Issue | None, arg: str | None, decided: bool
    ) -> None:
        try:
            done = await self.project.perform(command, issue, arg)
        except RemoteError as error:
            self.notify(str(error), severity="error")
            return
        if done.warning:
            self.notify(f"{done.text}. {done.warning}", severity="warning")
            return
        if command == "new_task" and done.task:
            created = self.store.issues.get(done.task)
            if created and not self.store.filter.shows(created):
                self.notify(f"{done.text} (hidden by the filter)")
                return
        moved = self.after_decision(issue) if decided and issue else ""
        self.notify(done.text + moved)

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
        chats = self.chats
        if chats.identifier == issue.identifier:
            self.focus_pane(CHAT)
            return
        if chats.busy:
            self.notify(
                f"{chats.name.capitalize()} is still answering: "
                "stop it with Esc in the chat, or wait",
                severity="warning",
            )
            return
        self.project.open_chat(issue)
        self.focus_pane(CHAT)
        self.enter_insert()

    def ask_console_about(self, issue: Issue) -> None:
        """Open the console with a message about `issue` started, to finish and send."""
        self.prefill_console(f"About {issue.identifier}: ")

    def prefill_console(self, text: str) -> None:
        """Open the console with `text` in its input, to change and send.

        A message you already started there is kept.
        """
        opened = self.open_console(None)
        if opened is None:
            return
        if opened:
            self.prefill(text)
        else:
            # A new console's first line clears the message box.
            self._prefill = text

    def prefill(self, text: str) -> None:
        field = self.chat_input
        if field.text.strip():
            return
        field.text = text
        field.go(len(field.text))
        self.enter_insert()

    def open_console(self, arg: str | None) -> bool | None:
        """True when the console was open already, False when it opens now, None
        when it cannot."""
        if arg not in (None, "new"):
            self.notify(
                f"Not a console option: {arg} (try :console new)", severity="warning"
            )
            return None
        fresh = arg == "new"
        chats = self.chats
        if chats.console and not fresh:
            self.focus_pane(CHAT)
            return True
        if chats.busy:
            self.notify(
                f"{chats.name.capitalize()} is still answering: "
                "stop it with Esc in the chat, or wait",
                severity="warning",
            )
            return None
        self.project.open_console(fresh)
        self.focus_pane(CHAT)
        self.enter_insert()
        return False

    def on_chat(self, generation: int, line: Line) -> None:
        if isinstance(line, Cleared):
            # The chat asked for is open: the status line names it now.
            self.refresh_status_line()
            text, self._prefill = self._prefill, None
            if text is not None and self.chats.console:
                # After the dock cleared the box for the new chat.
                self.call_later(self.prefill, text)
        elif isinstance(line, Closed) and not self.chats.opening:
            self.chat_closed()
        elif isinstance(line, QuestionAsked):
            if not self.show_console_question():
                self.chats.note(
                    "Waiting for your answer: press Esc to see the question"
                )
        elif isinstance(line, FinalReady):
            # Typing, help or the command line keep the keys: ask once they are done.
            if self.keys.mode is not Mode.NORMAL or isinstance(
                self.screen, ModalScreen
            ):
                self.chats.note("Ready to post: press Ctrl-s in the chat")
            else:
                self.dispatch(self.commands["post"])
        elif isinstance(line, Unsent):
            field = self.chat_input
            if not field.text:
                field.text = line.text

    def show_console_question(self) -> bool:
        """Show the next waiting question, unless typing, help or a dialog has the keys."""
        questions = self.chats.questions
        if (
            not questions
            or self.keys.mode is not Mode.NORMAL
            or isinstance(self.screen, ModalScreen)
        ):
            return False
        question = questions[0]
        # Answered once shown: no other dialog may show it while this one waits.
        self.chats.answered.add(question["id"])
        self.open_question(
            question["title"],
            question["text"],
            False,
            partial(self.console_answered, question["id"]),
        )
        return True

    def console_answered(self, question: int, reply: str | None) -> None:
        self.close_question()
        self.chats.answer(question, reply is not None)
        if reply is None:
            self.notify(CANCELLED)
        self.show_console_question()

    def close_chat(self) -> None:
        self.chats.close()

    def chat_closed(self) -> None:
        if self.focused_pane() == CHAT:
            self.focus_pane(DETAIL)
        if self.keys.mode is Mode.INSERT:
            self.leave_insert()
        self.show_workspace(DETAIL)
        self.refresh_status_line()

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
        field = self.chat_input
        text = field.text
        if not text.strip():
            return
        problem = self.chats.send(text)
        if problem is not None:
            self.notify(problem, severity="warning")
            return
        field.clear()

    def interrupt_chat(self) -> None:
        if not self.chats.interrupt():
            self.escape()

    def finalize_chat(self) -> None:
        if self.chats.final_ready:
            # Checked already and nothing sent since: no need to pay for it again.
            self.dispatch(self.commands["post"])
            return
        self.chats.ask_for_final()

    def post_final(self) -> None:
        self.chats.post()

    def yank_reply(self) -> None:
        self.run_worker(self.yank_last_reply(), group="yank", exclusive=True)

    async def yank_last_reply(self) -> None:
        try:
            reply = await self.project.last_reply()
        except RemoteError as error:
            self.notify(str(error), severity="error")
            return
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
            comments = await self.project.fetch_comments(issue)
        except RemoteError as error:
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

    def after_decision(self, issue: Issue) -> str:
        """Move on to the next task that needs you, unless you already moved."""
        if self.store.selected != issue.identifier:
            return ""
        if self.board.next_needing(1, from_top=True):
            return f" · next: {self.store.selected}"
        return " · nothing else needs you"

    def spawn(
        self, work: Work, group: str, *, exclusive: bool = False, fatal: bool = True
    ) -> None:
        self.run_worker(work, group=group, exclusive=exclusive, exit_on_error=fatal)

    def on_store(self, event: Event) -> None:
        if isinstance(event, Notice):
            self.notify(event.text, severity=event.severity)
        elif isinstance(event, TaskCreated):
            self.board.reveal(event.identifier)
        elif isinstance(event, JobEnded):
            self.notify_ended(event.job)
        elif isinstance(event, JobChanged) and event.identifier == self.store.selected:
            self.follow_log()
        elif isinstance(event, SelectionChanged):
            self.refresh_status_line()
            issue = self.highlighted_issue()
            if issue:
                self.project.reload_comments(issue, "discussion")
                self.follow_log()
