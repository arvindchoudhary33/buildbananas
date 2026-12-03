from collections.abc import Callable
from typing import ClassVar

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Static

YES_KEY = "y"
NOTE_HINT = "Enter sends · Esc cancels"
PROMPT = "\N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK} "

Answer = Callable[[str | None], None]


class QuestionLine(Vertical):
    """Asks before a write, under the workspace: `y` says yes and any other key no.

    Answers None to cancel, else the typed note ("" for a plain yes). While it asks,
    the app hands it every key.
    """

    COMPONENT_CLASSES: ClassVar[set[str]] = {"question--key"}
    DEFAULT_CSS = """
    QuestionLine {
        width: 1fr;
        height: auto;
        padding: 0 1;
        border: round $warning;
        border-title-color: $warning;
    }
    QuestionLine > #question-text { color: $foreground; }
    QuestionLine > #question-note { height: 1; }
    QuestionLine #question-prompt { width: 2; color: $warning; }
    QuestionLine Input, QuestionLine Input:focus {
        height: 1;
        border: none;
        padding: 0;
        background: transparent;
    }
    QuestionLine > #question-hint { color: $text-muted; }
    QuestionLine > .question--key { color: $warning; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.on_answer: Answer | None = None
        self.wants_note = False

    def compose(self) -> ComposeResult:
        yield Static(id="question-text", markup=False)
        with Horizontal(id="question-note"):
            yield Static(PROMPT, id="question-prompt", markup=False)
            yield Input(placeholder="note")
        yield Static(id="question-hint", markup=False)

    @property
    def is_open(self) -> bool:
        return self.on_answer is not None

    @property
    def field(self) -> Input:
        return self.query_one(Input)

    def ask(
        self, title: str, question: str, wants_note: bool, on_answer: Answer
    ) -> None:
        self.on_answer, self.wants_note = on_answer, wants_note
        self.border_title = title
        self.query_one("#question-text", Static).update(question)
        self.query_one("#question-note").display = wants_note
        key = self.get_component_rich_style("question--key", partial=True)
        hint = (
            Text(NOTE_HINT)
            if wants_note
            else Text.assemble((YES_KEY, key), " yes · any other key no")
        )
        self.query_one("#question-hint", Static).update(hint)
        self.field.value = ""
        self.display = True
        if wants_note:
            self.field.focus()

    def take_key(self, event: events.Key) -> bool:
        """Answer from a key; False leaves it to the note field."""
        if event.key == "escape":
            self.answer(None)
            return True
        if self.wants_note:
            return False
        self.answer("" if event.character == YES_KEY else None)
        return True

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.answer(event.value.strip() or None)

    def answer(self, reply: str | None) -> None:
        on_answer = self.on_answer
        if on_answer is None:
            return
        self.on_answer = None
        self.display = False
        on_answer(reply)
