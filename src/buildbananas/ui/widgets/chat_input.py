from collections.abc import Callable

from textual import events
from textual.message import Message
from textual.widgets import TextArea

from buildbananas.ui import vim

PLACEHOLDER = "i to type · Esc then Enter sends · Ctrl-g opens $EDITOR"


class ChatInput(TextArea):
    """The message box: read-only in Normal mode, where the app runs the vim keys on it."""

    DEFAULT_CSS = """
    ChatInput { height: auto; max-height: 8; }
    """

    class EditorRequested(Message):
        pass

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(compact=True, read_only=True, placeholder=PLACEHOLDER, id=id)
        # The unnamed register: what `dw`, `dd` and `yy` put there, and whether it is whole lines.
        self.register = ("", False)

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "ctrl+g":
            event.stop()
            event.prevent_default()
            self.post_message(self.EditorRequested())
            return
        if event.key == "shift+enter" and not self.read_only:
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        await super()._on_key(event)

    @property
    def index(self) -> int:
        return self.document.get_index_from_location(self.cursor_location)

    def go(self, index: int) -> None:
        self.cursor_location = self.document.get_location_from_index(index)

    def set_insert(self, insert: bool) -> None:
        self.read_only = not insert
        if not insert:
            # Vim steps back onto the last character typed.
            index = self.index
            if index > vim.line_start(self.text, index):
                self.go(index - 1)

    def move(self, motion: Callable[[str, int], int], count: int | None) -> None:
        index = self.index
        for _ in range(count or 1):
            index = motion(self.text, index)
        # Normal mode never rests past the last character.
        self.go(min(index, vim.last_char(self.text, index)))

    def left(self, count: int | None) -> None:
        index = self.index
        self.go(max(vim.line_start(self.text, index), index - (count or 1)))

    def right(self, count: int | None) -> None:
        index = self.index
        self.go(min(vim.last_char(self.text, index), index + (count or 1)))

    def line_start(self) -> None:
        self.go(vim.line_start(self.text, self.index))

    def line_end(self) -> None:
        self.go(vim.last_char(self.text, self.index))

    def append(self) -> None:
        index = self.index
        if index < vim.line_end(self.text, index):
            self.go(index + 1)

    def insert_line_start(self) -> None:
        self.go(vim.first_non_blank(self.text, self.index))

    def append_line_end(self) -> None:
        self.go(vim.line_end(self.text, self.index))

    def delete_object(
        self, span: Callable[[str, int], tuple[int, int]], change: bool = False
    ) -> None:
        start, end = span(self.text, self.index)
        self.cut(start, end, linewise=False)
        if not change:
            # Normal mode never rests past the last character.
            self.go(min(start, vim.last_char(self.text, start)))

    def open_line(self) -> None:
        end = vim.line_end(self.text, self.index)
        self.go(end)
        self.insert("\n")

    def delete_to(self, end_of: Callable[[str, int], int], count: int | None) -> None:
        start = end = self.index
        for _ in range(count or 1):
            end = end_of(self.text, end)
        self.cut(start, end, linewise=False)

    def delete_lines(self, count: int | None) -> None:
        start, end = vim.lines_span(self.text, self.index, count or 1)
        self.cut(start, end, linewise=True)
        self.go(vim.line_start(self.text, start))

    def cut(self, start: int, end: int, linewise: bool) -> None:
        if start >= end:
            return
        removed = self.text[start:end]
        if linewise:
            removed = (
                removed.removesuffix("\n")
                if removed.endswith("\n")
                else removed.removeprefix("\n")
            )
        self.register = (removed, linewise)
        location = self.document.get_location_from_index
        self.delete(location(start), location(end))
        self.go(start)

    def paste(self) -> None:
        text, linewise = self.register
        if not text:
            return
        index = self.index
        if linewise:
            end = vim.line_end(self.text, index)
            self.go(end)
            self.insert(f"\n{text}")
            self.go(end + 1)
            return
        if index < vim.line_end(self.text, index):
            self.go(index + 1)
        self.insert(text)
        self.go(self.index - 1)
