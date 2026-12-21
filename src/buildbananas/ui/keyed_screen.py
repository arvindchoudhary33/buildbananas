"""A screen whose keys run commands: the app's one key engine, which-key, toasts,
and the questions a command asks before it acts."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from textual import events
from textual.screen import Screen
from textual.timer import Timer

from buildbananas.core.commands import (
    COMMANDS,
    Command,
    Context,
    registry_problems,
)
from buildbananas.ui.keys.engine import (
    KeyEngine,
    Mode,
    Option,
    PassThrough,
    Pending,
    Run,
    Unbound,
)
from buildbananas.ui.keys.tokens import display, from_key
from buildbananas.ui.widgets.help_screen import HelpScreen, footer, help_sections
from buildbananas.ui.widgets.question_dialog import QuestionDialog
from buildbananas.ui.widgets.toast import ToastBar
from buildbananas.ui.widgets.which_key import WhichKey

WHICH_KEY_DELAY = 0.35
PENDING_TIMEOUT = 2.5
CANCELLED = "Nothing changed"

Handler = Callable[[int | None, str | None], None]


@dataclass(frozen=True)
class Question:
    """A write waiting for its answer, tied to what was selected when it was asked."""

    command: Command
    subject: str | None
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


class KeyedScreen(Screen):
    """Composes a `WhichKey` and a `ToastBar`; a subclass says which commands it
    runs, with a handler for each, and what they act on."""

    # Told when an answer comes back for something no longer selected.
    SELECTION_CHANGED = "The selection changed"

    def __init__(
        self,
        keys: KeyEngine,
        keymap_path: Path,
        commands: tuple[Command, ...],
        keymap_errors: Sequence[str] = (),
    ) -> None:
        super().__init__()
        self.keys = keys
        self.keymap_path = keymap_path
        self.keymap_errors = tuple(keymap_errors)
        self.commands = {command.id: command for command in commands}
        self.handlers: dict[str, Handler] = {}
        self._key_timers: list[Timer] = []
        self._which_key_options: tuple[Option, ...] = ()

    def scope(self) -> str | None:
        """Where the keys are pressed, which picks the bindings that apply."""
        raise NotImplementedError

    def context(self) -> Context:
        raise NotImplementedError

    def subject(self) -> str | None:
        """What is selected, which a question's answer must still find."""
        raise NotImplementedError

    def mode_left(self, mode: Mode) -> None:
        """The key just pressed ended `mode`."""

    def after_key(self) -> None:
        self.refresh_status_line()

    def dialog_closed(self) -> None:
        """A question or help went away and the keys are this screen's again."""

    def refresh_status_line(self) -> None:
        pass

    def show_keymap_errors(self) -> None:
        for error in self.keymap_errors:
            self.notify(error, severity="warning")

    def feed_key(self, event: events.Key) -> bool:
        mode = self.keys.mode
        result = self.keys.feed(from_key(event.key, event.character), self.scope())
        if mode is not Mode.NORMAL and self.keys.mode is Mode.NORMAL:
            self.mode_left(mode)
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
        self.after_key()
        return not isinstance(result, PassThrough)

    def unbound_reason(self, unbound: Unbound) -> str:
        help_key = self.key_for("help")
        hint = f": {help_key} lists every key" if help_key else ""
        return f"{unbound.keys} does nothing{hint}"

    def key_for(self, command: str) -> str | None:
        """The first key bound to `command`, as help shows it."""
        for binding in self.keys.bindings:
            if binding.command == command and binding.sequences:
                return display(binding.sequences[0])
        return None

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
        question = Question(command, self.subject(), count, arg)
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
        self.app.push_screen(QuestionDialog(title, text, wants_note), on_answer)
        self.refresh_status_line()

    def close_question(self) -> None:
        self.keys.enter(Mode.NORMAL)
        self.refresh_status_line()

    def answered(self, question: Question, reply: str | None) -> None:
        self.close_question()
        self.app.call_later(self.dialog_closed)
        if reply is None:
            self.notify(CANCELLED)
            return
        if self.subject() != question.subject:
            self.notify(f"{self.SELECTION_CHANGED}. {CANCELLED}", severity="warning")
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
        self.app.push_screen(screen, lambda _: self.closed_help())

    def closed_help(self) -> None:
        self.keys.enter(Mode.NORMAL)
        self.refresh_status_line()
        self.app.call_later(self.dialog_closed)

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

    def cancel_pending_keys(self) -> None:
        self.stop_key_timers()
        self.keys.reset()
        self.query_one(WhichKey).hide()
        self.refresh_status_line()

    def stop_key_timers(self) -> None:
        for timer in self._key_timers:
            timer.stop()
        self._key_timers.clear()
