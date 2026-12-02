from typing import ClassVar

from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static

ALLOW_KEY = "y"
ANSWERS = "y allow · any other key cancels"
NOTE_ANSWERS = "Enter sends · Esc cancels"


class ConfirmDialog(ModalScreen[str | None]):
    """Asks before a write. Dismisses with None to cancel, else the typed note ("" for a plain yes)."""

    DEFAULT_CSS = """
    ConfirmDialog { align: center middle; }
    #confirm-box {
        width: 72;
        max-width: 90%;
        height: auto;
        padding: 1 2;
        border: round $warning;
        border-title-color: $warning;
        border-title-style: bold;
        background: $surface;
    }
    #confirm-question { text-style: bold; }
    #confirm-box Input { margin-top: 1; }
    #confirm-answers { margin-top: 1; color: $text-muted; }
    """
    BINDINGS: ClassVar = [("escape", "cancel", "Cancel")]

    def __init__(self, title: str, question: str, wants_note: bool) -> None:
        super().__init__()
        self.title_text = title
        self.question = question
        self.wants_note = wants_note

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box") as box:
            box.border_title = self.title_text
            yield Static(self.question, id="confirm-question", markup=False)
            if self.wants_note:
                yield Input(placeholder="note")
            yield Static(
                NOTE_ANSWERS if self.wants_note else ANSWERS,
                id="confirm-answers",
                markup=False,
            )

    def on_key(self, event: events.Key) -> None:
        if self.wants_note:
            return
        event.stop()
        event.prevent_default()
        self.dismiss("" if event.character == ALLOW_KEY else None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)
