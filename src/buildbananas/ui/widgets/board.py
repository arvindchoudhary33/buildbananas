from collections.abc import Iterable
from typing import ClassVar

from rich.style import Style
from rich.text import Text
from textual import events
from textual.geometry import Region, Size
from textual.scroll_view import ScrollView
from textual.strip import Strip

from buildbananas.core.models import Issue
from buildbananas.state.store import (
    Event,
    FilterChanged,
    IssuesChanged,
    JobChanged,
    Store,
)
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
    """Tasks grouped by stage, drawn from the store.

    The cursor follows its row by key across rebuilds and stays on the same screen line.
    """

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

    def __init__(self, store: Store, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.store = store
        self.rows: list[Row] = []
        self.cursor = 0
        self.folded: set[str] = set()
        self.open_closed: set[str] = set()
        self.frame = 0
        self.restoring: tuple[str, int] | None = None

    def on_mount(self) -> None:
        self.set_interval(SPINNER_INTERVAL, self.spin)
        self.unsubscribe = self.store.subscribe(self.on_store)
        self.rebuild()

    def on_unmount(self) -> None:
        self.unsubscribe()

    def on_store(self, event: Event) -> None:
        if isinstance(event, IssuesChanged | JobChanged):
            self.rebuild()
        elif isinstance(event, FilterChanged):
            self.rebuild(first_if_gone=True)

    @property
    def row(self) -> Row | None:
        return self.rows[self.cursor] if self.rows else None

    @property
    def issue(self) -> Issue | None:
        row = self.row
        return row.issue if isinstance(row, TaskRow) else None

    def restore(
        self,
        key: str | None,
        line: int,
        folded: Iterable[str],
        open_closed: Iterable[str],
    ) -> None:
        """Start on `key` at screen `line` once rows arrive; call before the first issues."""
        self.folded, self.open_closed = set(folded), set(open_closed)
        self.restoring = (key, line) if key else None
        self.rebuild()

    def rebuild(self, select: str | None = None, first_if_gone: bool = False) -> None:
        current = self.row
        key = select or (current.key if current else None)
        line = self.cursor - round(self.scroll_y)
        self.rows = build_rows(
            self.store.issues.values(),
            self.store.agents,
            self.folded,
            self.open_closed,
            self.store.filter,
        )
        self.virtual_size = Size(0, len(self.rows))
        keys = [row.key for row in self.rows]
        if current is None and self.rows and self.restoring:
            key, line = self.restoring
            self.restoring = None
            anchored = key in keys
        else:
            anchored = current is not None and key in keys
        if anchored:
            self.cursor = keys.index(key)
        elif current is None or first_if_gone:
            self.cursor = next(
                (i for i, row in enumerate(self.rows) if isinstance(row, TaskRow)), 0
            )
        else:
            self.cursor = max(0, min(self.cursor, len(self.rows) - 1))
        self.refresh()
        self.call_after_refresh(self.place_cursor, line if anchored else None)
        self.publish()

    def place_cursor(self, line: int | None) -> None:
        if line is not None:
            self.scroll_to(y=self.cursor - line, animate=False, immediate=True)
        self.scroll_to_cursor()

    def publish(self) -> None:
        self.store.select(self.row.key if self.row else None)

    def move_to(self, index: int) -> None:
        if not self.rows:
            return
        index = max(0, min(index, len(self.rows) - 1))
        if index == self.cursor:
            return
        self.cursor = index
        self.refresh()
        self.scroll_to_cursor()
        self.publish()

    def move(self, delta: int) -> None:
        self.move_to(self.cursor + delta)

    def move_task(self, direction: int) -> None:
        step = self.cursor + direction
        while 0 <= step < len(self.rows):
            if isinstance(self.rows[step], TaskRow):
                self.move_to(step)
                return
            step += direction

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

    def scroll_to_cursor(self) -> None:
        if self.rows:
            self.scroll_to_region(
                Region(0, self.cursor, 1, 1), animate=False, immediate=True
            )

    def spin(self) -> None:
        if "running" in self.store.busy.values():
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
            if index == 0 and self.store.filter.active and self.store.issues:
                line = Text(style=base, no_wrap=True, end="")
                line.append("  no tasks match", self.style_of("muted"))
                line.truncate(width, overflow="ellipsis", pad=True)
                return Strip(line.render(self.app.console), width)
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
            job = self.store.agent(issue.identifier)
            mark = badge(issue, job.status if job else None, self.frame)
            tone = self.style_of(mark.tone)
            head = Text.assemble(
                (f"{mark.glyph} ", tone),
                (f"{issue.identifier}  ", self.style_of("muted")),
            )
            blocked = (
                f"  blocked by {', '.join(issue.blockers)}"
                if issue.blockers and not issue.closed
                else ""
            )
            chip = Text.assemble(
                (blocked, self.style_of("muted")), (f"  {mark.label} ", tone)
            )
            room = max(0, width - head.cell_len - chip.cell_len)
            title = Text(issue.title, no_wrap=True)
            title.truncate(room, overflow="ellipsis", pad=True)
            line.append_text(head)
            line.append_text(title)
            line.append_text(chip)
