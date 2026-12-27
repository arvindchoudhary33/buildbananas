"""What the selected task can do now, one line each, to run one from."""

from collections.abc import Sequence
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from buildbananas.core.commands import Command

CLOSE_HINT = "j/k move · Enter or click runs · q or Esc closes"
KEY_WIDTH = 6
# Where the command's own text says more than a task needs.
LABELS = {"open": "open in the workspace"}

Entry = tuple[Command, str | None]


def menu_row(entry: Entry) -> Text:
    command, key = entry
    row = Text(no_wrap=True, overflow="ellipsis")
    row.append((key or "").ljust(KEY_WIDTH), style="bold")
    text = LABELS.get(command.id, command.description)
    row.append(text[0].upper() + text[1:])
    return row


class ActionMenuScreen(ModalScreen[Command | None]):
    """Dismisses with the chosen command, or None."""

    AUTO_FOCUS = "OptionList"
    DEFAULT_CSS = """
    ActionMenuScreen { align: center middle; }
    #actions-box {
        width: 60;
        max-width: 90%;
        height: auto;
        max-height: 80%;
        padding: 0 1;
        border: round $accent;
        border-title-color: $accent;
        border-title-style: bold;
        background: $surface;
    }
    #actions-box > OptionList {
        height: auto;
        max-height: 100%;
        background: $surface;
        border: none;
        padding: 0;
    }
    """
    BINDINGS: ClassVar = [
        Binding("j,down", "move(1)", show=False),
        Binding("k,up", "move(-1)", show=False),
        Binding("g,home", "edge(0)", show=False),
        Binding("G,end", "edge(-1)", show=False),
        Binding("escape,q", "close", show=False),
    ]

    def __init__(self, title: str, entries: Sequence[Entry]) -> None:
        super().__init__()
        self.title_text = title
        self.entries = list(entries)

    def compose(self) -> ComposeResult:
        with Vertical(id="actions-box") as box:
            box.border_title = self.title_text
            box.border_subtitle = CLOSE_HINT
            yield OptionList(*(Option(menu_row(entry)) for entry in self.entries))

    @property
    def options(self) -> OptionList:
        return self.query_one(OptionList)

    def action_move(self, step: int) -> None:
        if step > 0:
            self.options.action_cursor_down()
        else:
            self.options.action_cursor_up()

    def action_edge(self, index: int) -> None:
        self.options.highlighted = index % len(self.entries)

    def action_close(self) -> None:
        self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.entries[event.option_index][0])
