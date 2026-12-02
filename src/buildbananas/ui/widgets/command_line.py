from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Input, Static

COMMAND_PROMPT = ":"


class CommandLine(Horizontal):
    DEFAULT_CSS = """
    CommandLine {
        height: 1;
        display: none;
    }
    CommandLine > Static {
        width: auto;
    }
    CommandLine > Input {
        width: 1fr;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(COMMAND_PROMPT, markup=False)
        yield Input(compact=True, select_on_focus=False)

    @property
    def is_open(self) -> bool:
        return self.display

    def open(self, prompt: str = COMMAND_PROMPT) -> None:
        self.query_one(Static).update(prompt)
        field = self.query_one(Input)
        field.value = ""
        self.display = True
        field.focus()

    def close(self) -> None:
        self.display = False
