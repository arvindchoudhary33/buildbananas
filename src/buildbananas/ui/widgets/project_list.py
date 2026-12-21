"""Every project bananad knows, one line each: what runs and what waits for you."""

from collections.abc import Sequence
from typing import ClassVar

from rich.style import Style
from rich.text import Text
from textual.strip import Strip
from textual.widget import Widget

from buildbananas.state.store import ProjectEntry
from buildbananas.ui.widgets.board import CURSOR_BAR

COLUMNS = ("running", "waiting", "failed")
GAP = "  "
EMPTY = "No projects yet: start buildbananas in a git repo to add one"


class ProjectList(Widget, can_focus=True):
    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "project-list--cursor",
        "project-list--cursor-blurred",
        "project-list--bar",
        "project-list--muted",
        "project-list--waiting",
        "project-list--error",
    }
    DEFAULT_CSS = """
    ProjectList { overflow: hidden; }
    ProjectList > .project-list--cursor { background: $panel; }
    ProjectList > .project-list--cursor-blurred { background: $surface; }
    ProjectList > .project-list--bar { color: $primary; }
    ProjectList > .project-list--muted { color: $text-muted; }
    ProjectList > .project-list--waiting { color: $warning; }
    ProjectList > .project-list--error { color: $error; }
    """

    def __init__(self, id: str | None = None) -> None:
        super().__init__(id=id)
        self.entries: tuple[ProjectEntry, ...] = ()
        self.cursor = 0
        # Until bananad first answers, there is no list to call empty.
        self.loaded = False

    @property
    def selected(self) -> ProjectEntry | None:
        return self.entries[self.cursor] if self.entries else None

    def show(self, entries: Sequence[ProjectEntry]) -> None:
        """Keeps the cursor on the same project, as projects come and go."""
        selected = self.selected
        self.entries = tuple(entries)
        self.loaded = True
        paths = [entry.path for entry in self.entries]
        if selected and selected.path in paths:
            self.cursor = paths.index(selected.path)
        else:
            self.cursor = max(0, min(self.cursor, len(self.entries) - 1))
        self.refresh()

    def move(self, delta: int) -> None:
        self.move_to(self.cursor + delta)

    def move_to(self, index: int) -> None:
        if self.entries:
            self.cursor = max(0, min(index, len(self.entries) - 1))
            self.refresh()

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        base = self.rich_style
        if not self.loaded or (y > 0 and y > len(self.entries)):
            return Strip.blank(width, base)
        line = Text(style=base, no_wrap=True, end="")
        if not self.entries:
            if y == 0:
                line.append(f" {EMPTY}", self.tone("muted"))
        else:
            names = max(len(entry.name) for entry in self.entries)
            if y == 0:
                line.append(
                    f" {'':<{names}}{GAP}{GAP.join(COLUMNS)}", self.tone("muted")
                )
            else:
                line = self.row(y - 1, names, base)
        line.truncate(width, overflow="ellipsis", pad=True)
        return Strip(line.render(self.app.console), width)

    def row(self, index: int, names: int, base: Style) -> Text:
        entry = self.entries[index]
        selected = index == self.cursor
        if selected:
            cursor = "cursor" if self.has_focus else "cursor-blurred"
            base += self.tone(cursor)
        line = Text(style=base, no_wrap=True, end="")
        line.append(
            CURSOR_BAR if selected and self.has_focus else " ", self.tone("bar")
        )
        line.append(f"{entry.name:<{names}}{GAP}")
        counts = entry.counts
        if counts is None:
            line.append(entry.error or "not loaded", self.tone("error"))
            return line
        values = (counts.running, counts.waiting, counts.failed)
        for index, (column, value) in enumerate(zip(COLUMNS, values, strict=True)):
            if index:
                line.append(GAP)
            line.append(str(value).rjust(len(column)), self.tone_of(column, value))
        return line

    def tone_of(self, column: str, value: int) -> Style:
        if not value:
            return self.tone("muted")
        tone = {"waiting": "waiting", "failed": "error"}.get(column)
        return self.tone(tone) if tone else Style()

    def tone(self, name: str) -> Style:
        return self.get_component_rich_style(f"project-list--{name}", partial=True)

    def on_focus(self) -> None:
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()
