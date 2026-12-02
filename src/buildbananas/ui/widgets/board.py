from collections.abc import Iterable, Mapping
from typing import ClassVar

from rich.style import Style
from rich.text import Text
from textual import events
from textual.geometry import Region, Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip

from buildbananas.core.models import Issue
from buildbananas.ui.board_rows import (
    ClosedRow,
    Row,
    StageRow,
    TaskRow,
    badge,
    build_rows,
    stage_name,
)

SPINNER_INTERVAL = 0.1
CURSOR_BAR = "▌"


class Board(ScrollView, can_focus=True):
    """Tasks grouped by stage; the cursor follows a task by its ID across rebuilds."""

    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "board--cursor",
        "board--cursor-blurred",
        "board--bar",
        "board--stage",
        "board--muted",
        "board--review",
        "board--work",
        "board--todo",
    }
    DEFAULT_CSS = """
    Board {
        overflow-x: hidden;
        scrollbar-size-vertical: 1;
    }
    Board > .board--cursor { background: $panel; }
    Board > .board--cursor-blurred { background: $surface; }
    Board > .board--bar { color: $primary; }
    Board > .board--stage { color: $text-muted; text-style: bold; }
    Board > .board--muted { color: $text-muted; }
    Board > .board--review { color: $warning; }
    Board > .board--work { color: $success; }
    Board > .board--todo { color: $foreground; }
    """

    class Highlighted(Message):
        def __init__(self, row: Row | None) -> None:
            super().__init__()
            self.row = row

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.rows: list[Row] = []
        self.cursor = 0
        self.issues: list[Issue] = []
        self.agents: dict[str, str] = {}
        self.folded: set[str] = set()
        self.open_closed: set[str] = set()
        self.frame = 0

    def on_mount(self) -> None:
        self.set_interval(SPINNER_INTERVAL, self.spin)

    @property
    def row(self) -> Row | None:
        return self.rows[self.cursor] if self.rows else None

    @property
    def issue(self) -> Issue | None:
        row = self.row
        return row.issue if isinstance(row, TaskRow) else None

    def show(
        self,
        issues: Iterable[Issue],
        agents: Mapping[str, str],
        select: str | None = None,
    ) -> None:
        self.issues = list(issues)
        self.agents = dict(agents)
        self.rebuild(select)
        self.post_message(self.Highlighted(self.row))

    def set_agents(self, agents: Mapping[str, str]) -> None:
        before = self.row
        self.agents = dict(agents)
        self.rebuild()
        if self.row != before:
            self.post_message(self.Highlighted(self.row))

    def rebuild(self, select: str | None = None) -> None:
        current = self.row
        key = select or (current.key if current else None)
        self.rows = build_rows(self.issues, self.agents, self.folded, self.open_closed)
        self.virtual_size = Size(0, len(self.rows))
        keys = [row.key for row in self.rows]
        if key in keys:
            self.cursor = keys.index(key)
        elif current is None:
            self.cursor = next(
                (i for i, row in enumerate(self.rows) if isinstance(row, TaskRow)), 0
            )
        else:
            self.cursor = max(0, min(self.cursor, len(self.rows) - 1))
        self.refresh()
        self.call_after_refresh(self.scroll_to_cursor)

    def move_to(self, index: int) -> None:
        if not self.rows:
            return
        index = max(0, min(index, len(self.rows) - 1))
        if index == self.cursor:
            return
        self.cursor = index
        self.refresh()
        self.scroll_to_cursor()
        self.post_message(self.Highlighted(self.row))

    def move(self, delta: int) -> None:
        self.move_to(self.cursor + delta)

    def hop(self, direction: int, count: int = 1) -> None:
        index = self.cursor
        for _ in range(count):
            step = index + direction
            while 0 <= step < len(self.rows) and not isinstance(
                self.rows[step], StageRow
            ):
                step += direction
            if not 0 <= step < len(self.rows):
                break
            index = step
        self.move_to(index)

    def toggle_fold(self) -> None:
        row = self.row
        if isinstance(row, StageRow):
            self.folded ^= {row.stage}
            key = row.key
        elif isinstance(row, ClosedRow):
            self.open_closed ^= {row.stage}
            key = row.key
        elif isinstance(row, TaskRow):
            self.folded.add(row.issue.stage)
            key = f"stage:{row.issue.stage}"
        else:
            return
        self.rebuild(key)
        if self.row != row:
            self.post_message(self.Highlighted(self.row))

    def scroll_to_cursor(self) -> None:
        if self.rows:
            self.scroll_to_region(
                Region(0, self.cursor, 1, 1), animate=False, immediate=True
            )

    def spin(self) -> None:
        if "running" in self.agents.values():
            self.frame += 1
            self.refresh()

    def on_click(self, event: events.Click) -> None:
        offset = event.get_content_offset(self)
        if offset is not None:
            self.move_to(offset.y + round(self.scroll_y))

    def render_line(self, y: int) -> Strip:
        width = self.scrollable_content_region.width
        index = y + round(self.scroll_y)
        base = self.rich_style
        if not 0 <= index < len(self.rows):
            return Strip.blank(width, base)
        selected = index == self.cursor
        if selected:
            name = "board--cursor" if self.has_focus else "board--cursor-blurred"
            base += self.get_component_rich_style(name)
        line = Text(style=base, no_wrap=True, end="")
        bar = CURSOR_BAR if selected and self.has_focus else " "
        line.append(bar, self.style_of("bar"))
        self.render_row(self.rows[index], line, width - 1)
        line.truncate(width, overflow="ellipsis", pad=True)
        return Strip(line.render(self.app.console), width)

    def style_of(self, tone: str) -> Style:
        return self.get_component_rich_style(f"board--{tone}", partial=True)

    def render_row(self, row: Row, line: Text, width: int) -> None:
        if isinstance(row, StageRow):
            line.append("▸ " if row.folded else "▾ ", self.style_of("muted"))
            line.append(stage_name(row.stage).upper(), self.style_of("stage"))
            line.append(f"  {row.count}", self.style_of("muted"))
            if row.waiting:
                line.append(" · ", self.style_of("muted"))
                line.append(f"{row.waiting} waiting", self.style_of("review"))
        elif isinstance(row, ClosedRow):
            line.append("  ▾ " if row.open else "  ▸ ", self.style_of("muted"))
            line.append(f"{row.count} closed", self.style_of("muted"))
        else:
            issue = row.issue
            mark = badge(issue, self.agents.get(issue.identifier), self.frame)
            tone = self.style_of(mark.tone)
            head = Text.assemble(
                (f"{mark.glyph} ", tone),
                (f"{issue.identifier}  ", self.style_of("muted")),
            )
            chip = Text.assemble((f"  {mark.label} ", tone))
            room = max(0, width - head.cell_len - chip.cell_len)
            title = Text(issue.title, no_wrap=True)
            title.truncate(room, overflow="ellipsis", pad=True)
            line.append_text(head)
            line.append_text(title)
            line.append_text(chip)
