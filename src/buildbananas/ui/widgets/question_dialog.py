from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static

YES_KEY = "y"
NOTE_HINT = "Enter sends · Esc cancels"
YES_HINT = f"[$warning]{YES_KEY}[/] yes · any other key no"
PROMPT = "\N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK} "


class QuestionDialog(ModalScreen[str | None]):
    """Asks before a write, over the dimmed workspace: `y` says yes and any other key no.

    Dismisses with None to cancel, else the typed note ("" for a plain yes). While it
    asks, the app hands it every key.
    """

    DEFAULT_CSS = """
    QuestionDialog { align: center middle; }
    #question-box {
        width: 64;
        max-width: 90%;
        height: auto;
        padding: 1 2;
        border: round $warning;
        border-title-color: $warning;
        border-title-style: bold;
        border-subtitle-color: $text-muted;
        background: $surface;
    }
    #question-text { color: $foreground; }
    #question-note { height: 1; margin-top: 1; }
    #question-prompt { width: 2; color: $warning; }
    #question-note Input, #question-note Input:focus {
        height: 1;
        border: none;
        padding: 0;
        background: transparent;
    }
    """

    def __init__(self, title: str, question: str, wants_note: bool) -> None:
        super().__init__()
        self.title_text = title
        self.question = question
        self.wants_note = wants_note

    def compose(self) -> ComposeResult:
        with Vertical(id="question-box") as box:
            box.border_title = self.title_text
            box.border_subtitle = NOTE_HINT if self.wants_note else YES_HINT
            yield Static(Text(self.question), id="question-text")
            if self.wants_note:
                with Horizontal(id="question-note"):
                    yield Static(PROMPT, id="question-prompt", markup=False)
                    yield Input(placeholder="note")

    @property
    def field(self) -> Input:
        return self.query_one(Input)

    def take_key(self, event: events.Key) -> bool:
        """Answer from a key; False leaves it to the note field."""
        if event.key == "escape":
            self.dismiss(None)
            return True
        if self.wants_note:
            return False
        self.dismiss("" if event.character == YES_KEY else None)
        return True

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value.strip() or None)
