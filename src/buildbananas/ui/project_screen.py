"""One project's screen: its task board, the selected task, and its open chat.

The app around it holds the keymap and the connection to bananad; the keys you
press here run this screen's commands.
"""

import os
import shlex
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path

from textual import events, on
from textual.app import ComposeResult, SuspendNotSupported
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Input

from buildbananas.bananad.remote import RemoteError, RemoteProject, Session
from buildbananas.core.build_report import branch_of, commands_of
from buildbananas.core.commands import (
    BOARD,
    CHAT,
    COMMANDS,
    DETAIL,
    GLOBAL,
    PANE_NAMES,
    PANES,
    PROMPT,
    SEARCH,
    Command,
    CommandLineError,
    Context,
    has_stage_chat,
    menu_commands,
    resolve,
    scoped,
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
from buildbananas.ui.board_rows import DONE, TaskRow, stage_name
from buildbananas.ui.keyed_screen import CANCELLED, KeyedScreen, check_handlers
from buildbananas.ui.keys.engine import (
    KeyEngine,
    Mode,
    Unbound,
)
from buildbananas.ui.keys.tokens import display
from buildbananas.ui.widgets.action_menu import ActionMenuScreen
from buildbananas.ui.widgets.board import Board
from buildbananas.ui.widgets.chat_dock import ChatDock
from buildbananas.ui.widgets.chat_input import ChatInput
from buildbananas.ui.widgets.chat_list import ChatListScreen
from buildbananas.ui.widgets.command_line import CommandLine
from buildbananas.ui.widgets.detail import LOG, Detail
from buildbananas.ui.widgets.status_line import StatusLine
from buildbananas.ui.widgets.toast import ToastBar
from buildbananas.ui.widgets.which_key import WhichKey

NARROW_WIDTH = 100
VIEW_SAVE_INTERVAL = 2.0
JOB_POLL_INTERVAL = 2.0
PANE_TARGETS = {BOARD: "#board", DETAIL: "#detail-body", CHAT: "#chat-input"}

NO_FOLDS = "Nothing to fold in the chat"
# Commands a project screen runs: those of its panes, and those that work anywhere.
PROJECT_COMMANDS = scoped(COMMANDS, (GLOBAL, *PANES, SEARCH, PROMPT))


HINTS = {
    BOARD: (
        ("down", "move"),
        ("open", "open"),
        ("new_task", "new"),
        ("search", "filter"),
    ),
    DETAIL: (("down", "scroll"), ("back", "back"), ("next_tab", "tab")),
    CHAT: (("focus_board", "tasks"), ("close_chat", "close")),
}


class ProjectScreen(KeyedScreen):
    """One project: its tasks, the selected one, and its open chat."""

    SELECTION_CHANGED = "The selected task changed"

    def __init__(
        self,
        path: str,
        folder: str,
        session: Session,
        keys: KeyEngine,
        keymap_path: Path,
        keymap_errors: Sequence[str] = (),
        view_root: Path | None = None,
    ) -> None:
        """`path`: a folder in the repo whose project bananad shows."""
        super().__init__(keys, keymap_path, PROJECT_COMMANDS, keymap_errors)
        # The board is titled after the folder you work in, not the Linear project.
        self.folder = folder
        self.project = RemoteProject(path, session, self.spawn)
        self.store = self.project.store
        self.chats = self.project.chats
        self.chat_dock = ChatDock(self.chats, id=CHAT)
        self.view_root = view_root or view_files.default_root()
        self.saved_view: View | None = None
        self.write_warned = False
        # Console text to put in the message box once the console has opened.
        self._prefill: str | None = None
        self.handlers = {
            "down": lambda count, _: self.move(count or 1),
            "up": lambda count, _: self.move(-(count or 1)),
            "top": lambda count, _: self.jump(count, end=False),
            "bottom": lambda count, _: self.jump(count, end=True),
            "half_page_down": lambda *_: self.half_page(1),
            "half_page_up": lambda *_: self.half_page(-1),
            "prev_group": lambda count, _: self.board.hop(-1, count or 1),
            "next_group": lambda count, _: self.board.hop(1, count or 1),
            "open": lambda *_: self.open_row(),
            "actions": lambda *_: self.open_actions(),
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
            "chats": lambda *_: self.open_chat_list(),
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
            "close_chat": lambda *_: self.close_chat(),
            "refresh": lambda *_: self.action_refresh(),
            "command_line": lambda *_: self.open_command_line(),
            "help": lambda *_: self.open_help(),
            "projects": lambda *_: self.show_projects(),
            # Queued after the question's deferred focus, so the view saves your pane.
            "quit": lambda *_: self.app.call_later(self.app.exit),
        }
        check_handlers(PROJECT_COMMANDS, self.handlers)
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
    def repo(self) -> str | None:
        return self.project.repo

    @property
    def workflow(self) -> Workflow:
        return self.store.workflow

    @property
    def view_folder(self) -> Path:
        return project_folder(self.view_root, self.workflow.project, self.repo)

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
        self.show_keymap_errors()
        self.narrow = self.app.size.width < NARROW_WIDTH
        self.apply_zoom()
        self.run_worker(self.connect(), group="bananad-start")

    async def connect(self) -> None:
        try:
            await self.project.open()
            # The view is the project's, and its rows come with the snapshot.
            self.restore_view()
            await self.project.follow()
        except RemoteError as error:
            # Back to the list of projects, which tells why; a question or help
            # opened meanwhile goes with this screen.
            self.pop_until_active()
            self.dismiss(str(error))
            return
        if not self.project.linked:
            self.ask_to_set_up()
            return
        self.action_refresh()
        # On a widget, not the app: an app timer outlives the widgets at shutdown.
        self.board.set_interval(VIEW_SAVE_INTERVAL, self.save_view)
        self.board.set_interval(JOB_POLL_INTERVAL, self.follow_log)

    def ask_to_set_up(self) -> None:
        self.open_question(
            f"Set up {self.folder}?",
            f"{self.folder} is not linked to a Linear project, so it shows no tasks. "
            "Set it up now?",
            False,
            self.set_up_answered,
        )

    def set_up_answered(self, reply: str | None) -> None:
        self.close_question()
        self.app.call_later(self.dialog_closed)
        if reply is None:
            self.notify(f"Run :setup to link {self.folder} to a Linear project")
            return
        self.prefill_console(SETUP_REQUEST)

    def follow_log(self) -> None:
        self.spawn(self.project.follow_log, "log", exclusive=True, fatal=False)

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

    def show_projects(self) -> None:
        self.save_view()
        self.dismiss(None)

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

    def scope(self) -> str | None:
        return self.focused_pane()

    def subject(self) -> str | None:
        issue = self.highlighted_issue()
        return issue.identifier if issue else None

    def mode_left(self, mode: Mode) -> None:
        if mode is Mode.SEARCH:
            self.store.set_filter(self._filter_before)
        if mode in (Mode.COMMAND, Mode.SEARCH):
            self.close_command_line()
        if mode is Mode.INSERT:
            self.focus_pane(BOARD)

    def after_key(self) -> None:
        self.refresh_status_line()
        self.show_console_question()

    def dialog_closed(self) -> None:
        self.show_console_question()

    def unbound_reason(self, unbound: Unbound) -> str:
        if unbound.panes:
            where = " and the ".join(PANE_NAMES[pane] for pane in unbound.panes)
            return f"{unbound.keys} works in the {where}"
        return super().unbound_reason(unbound)

    def context(self) -> Context:
        return self.context_for(self.highlighted_issue())

    def context_for(self, issue: Issue | None) -> Context:
        return self.project.context_for(issue)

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
            command, arg = resolve(PROJECT_COMMANDS, event.value)
        except CommandLineError as error:
            self.notify(str(error), severity="error")
            return
        # After the focus is back where it was, as what a command does depends on the pane.
        self.app.call_later(self.dispatch, command, None, arg)

    def refresh_status_line(self) -> None:
        chats = self.chats
        if self.focused_pane() == CHAT and chats.is_open:
            subject = "console" if chats.console else chats.identifier or ""
        else:
            issue = self.highlighted_issue()
            subject = issue.identifier if issue else ""
        self.query_one(StatusLine).show_state(
            self.keys.mode.value, subject, self.keys.pending, self.key_hint()
        )

    def key_hint(self) -> str:
        """The keys that matter where the focus is, from the keymap in use."""
        pane = self.focused_pane()
        if pane is None or self.keys.mode in (Mode.COMMAND, Mode.SEARCH):
            return ""
        if pane == CHAT and self.keys.mode is Mode.INSERT:
            wanted = (("send", "send"), ("interrupt", "stop"))
            tail = ["Esc leave"]
        else:
            wanted = HINTS[pane]
            tail = []
        first = {
            b.command: display(b.sequences[0])
            for b in self.keys.bindings
            if b.sequences
        }
        shown = [
            f"{first[command]} {label}" for command, label in wanted if command in first
        ]
        return " · ".join(shown + tail)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        # Shutting down removes the widgets, and focus moves as each one goes.
        if not self.app.is_running:
            return
        command_line = self.query_one(CommandLine)
        if command_line.is_open and event.widget not in command_line.query(Input):
            self.close_command_line(restore_focus=False)
        # Where the focus is now, not where this event says it went: a command
        # from the `:` line may have focused the chat since the line gave focus back.
        self.sync_typing()
        pane = self.focused_pane()
        if pane is not None and pane != self._pane:
            self._pane = pane
            self.zoomed = False
            self.apply_zoom()
        self.refresh_status_line()

    def focused_pane(self) -> str | None:
        # The app's: none while a dialog or help sits over this screen.
        node = self.app.focused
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
        if pane is not None and (self.zoomed or self.narrow):
            self.maximize(self.query_one(f"#{pane}"), container=False)
        else:
            self.minimize()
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

    def open_actions(self) -> None:
        issue = self.highlighted_issue()
        if issue is None or not isinstance(self.board.row, TaskRow):
            self.board.toggle_fold()
            return
        entries = [
            (command, self.key_for(command.id))
            for command in menu_commands(self.context())
        ]
        self.keys.enter(Mode.MENU)
        self.refresh_status_line()
        title = f"{issue.identifier} · {stage_name(issue.stage)}"
        self.app.push_screen(ActionMenuScreen(title, entries), self.action_chosen)

    def action_chosen(self, command: Command | None) -> None:
        self.keys.enter(Mode.NORMAL)
        self.refresh_status_line()
        self.app.call_later(self.dialog_closed)
        if command is not None:
            self.app.call_later(self.dispatch, command)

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

    def open_chat_list(self) -> None:
        """Every chat the project can open, to pick one from."""

        async def show() -> None:
            try:
                entries = await self.project.call("chats.list")
            except RemoteError as error:
                self.notify(str(error), severity="warning")
                return
            self.keys.enter(Mode.CHATS)
            self.refresh_status_line()
            self.app.push_screen(ChatListScreen(entries), self.chat_chosen)

        self.spawn(show, "chats", fatal=False)

    def chat_chosen(self, entry: dict | None) -> None:
        self.keys.enter(Mode.NORMAL)
        self.refresh_status_line()
        self.app.call_later(self.dialog_closed)
        if entry is None:
            return
        if entry["console"]:
            self.open_console(None)
            return
        issue = self.store.issues.get(entry["identifier"])
        if issue is not None:
            self.board.reveal(issue.identifier)
            self.open_chat_on(issue)

    def open_chat(self) -> None:
        issue = self.highlighted_issue()
        if issue is not None:
            self.open_chat_on(issue)

    def open_chat_on(self, issue: Issue) -> None:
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
                "stop it with Ctrl-x in the chat, or wait",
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
        field.move_cursor(field.document.end)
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
                "stop it with Ctrl-x in the chat, or wait",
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
                self.app.call_later(self.prefill, text)
        elif isinstance(line, Closed) and not self.chats.opening:
            self.chat_closed()
        elif isinstance(line, QuestionAsked):
            if not self.show_console_question():
                self.chats.note(
                    "Waiting for your answer: press Esc to see the question"
                )
        elif isinstance(line, FinalReady):
            # Typing, help or the command line keep the keys: ask once they are done.
            if not self.keys_free():
                self.chats.note("Ready to post: press Ctrl-s in the chat")
            else:
                self.dispatch(self.commands["post"])
        elif isinstance(line, Unsent):
            field = self.chat_input
            if not field.text:
                field.text = line.text

    def sync_typing(self) -> None:
        """The keys type into the chat's box exactly while it has the focus."""
        typing = self.app.focused is self.chat_input
        if self.keys.mode is Mode.INSERT and not typing:
            self.leave_insert()
        elif self.keys.mode is Mode.NORMAL and typing:
            self.enter_insert()

    def close_question(self) -> None:
        super().close_question()
        # The dialog's focus is restored after it goes.
        self.app.call_later(self.sync_typing)

    def keys_free(self) -> bool:
        """No help or dialog is open, and no draft is being typed in the chat."""
        if isinstance(self.app.screen, ModalScreen):
            return False
        if self.keys.mode is Mode.INSERT:
            return not self.chat_input.text
        return self.keys.mode is Mode.NORMAL

    def show_console_question(self) -> bool:
        """Show the next waiting question, unless typing, help or a dialog has the keys."""
        questions = self.chats.questions
        if not questions or not self.keys_free():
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

    def enter_insert(self) -> None:
        self.keys.enter(Mode.INSERT)
        self.refresh_status_line()

    def leave_insert(self) -> None:
        self.keys.enter(Mode.NORMAL)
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
            self.notify("The chat is not answering")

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
        self.app.copy_to_clipboard(reply)
        self.notify("Yanked the last reply")

    def copy_task_part(self, what: str, part: Callable[[Issue], str]) -> None:
        issue = self.highlighted_issue()
        # `available` refuses these without a task.
        assert issue is not None
        self.app.copy_to_clipboard(part(issue))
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
        self.app.copy_to_clipboard(text)
        self.notify(f"Copied the {what} of {issue.identifier}")

    def open_in_linear(self) -> None:
        issue = self.highlighted_issue()
        assert issue is not None
        self.app.open_url(issue.url)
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
            with self.app.suspend():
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
        field.move_cursor(field.document.end)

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
