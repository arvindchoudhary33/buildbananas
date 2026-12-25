"""Every chat the project can open, one line each, to pick one from."""

import time
from collections.abc import Sequence
from typing import Any, ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from buildbananas.ui.board_rows import short_age

CLOSE_HINT = "j/k move · Enter opens · q or Esc closes"
LIVE = "●"
CONSOLE_ABOUT = "talks across every task"
IDENTIFIER_WIDTH = 9
STAGE_WIDTH = 8
AGE_WIDTH = 5

Entry = dict[str, Any]


def chat_row(entry: Entry, now: float) -> Text:
    """`● PRE-489  design  3h   Chat list panel`: a dot while an agent runs, and
    "open" where the age goes for the chat that is open now."""
    console = entry["console"]
    if entry["open"]:
        when = "open"
    elif entry["updated_at"] is not None:
        when = short_age(now - entry["updated_at"])
    else:
        when = ""
    row = Text(no_wrap=True, overflow="ellipsis")
    row.append(f"{LIVE} " if entry["live"] else "  ", style="bold")
    row.append(
        ("console" if console else entry["identifier"]).ljust(IDENTIFIER_WIDTH),
        style="bold",
    )
    row.append(("" if console else entry["stage"]).ljust(STAGE_WIDTH), style="dim")
    row.append(when.ljust(AGE_WIDTH), style="dim")
    row.append(CONSOLE_ABOUT if console else entry["title"])
    return row


class ChatListScreen(ModalScreen[Entry | None]):
    """Dismisses with the chosen entry, or None."""

    AUTO_FOCUS = "OptionList"
    DEFAULT_CSS = """
    ChatListScreen { align: center middle; }
    #chats-box {
        width: 100;
        max-width: 90%;
        height: auto;
        max-height: 80%;
        padding: 0 1;
        border: round $accent;
        border-title-color: $accent;
        border-title-style: bold;
        background: $surface;
    }
    #chats-box > OptionList {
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

    def __init__(self, entries: Sequence[Entry]) -> None:
        super().__init__()
        self.entries = list(entries)
        self.now = time.time()
        self.fitted = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="chats-box") as box:
            box.border_title = "Chats"
            box.border_subtitle = CLOSE_HINT
            yield OptionList(*self.rows(None))

    def rows(self, width: int | None) -> list[Option]:
        rows = [chat_row(entry, self.now) for entry in self.entries]
        if width is not None:
            for row in rows:
                row.truncate(width, overflow="ellipsis")
        return [Option(row) for row in rows]

    def on_mount(self) -> None:
        self.call_after_refresh(self.fit)

    def on_resize(self) -> None:
        self.fit()

    def fit(self) -> None:
        """A title longer than the list ends in an ellipsis, as the board's do, instead
        of wrapping onto a second line."""
        width = self.options.scrollable_content_region.width
        if not width or width == self.fitted:
            return
        self.fitted = width
        highlighted = self.options.highlighted
        self.options.clear_options()
        self.options.add_options(self.rows(width))
        self.options.highlighted = highlighted or 0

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
        self.dismiss(self.entries[event.option_index])
