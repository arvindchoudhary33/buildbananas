import time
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
    DONE,
    GROUPS,
    NEEDS_YOU,
    TODO,
    Badge,
    DoneRow,
    GapRow,
    GroupRow,
    Row,
    TaskRow,
    age,
    badge,
    build_rows,
    group_of,
)

AGE_TICK = 30.0
CURSOR_BAR = "▌"
AGE_WIDTH = 3


class Board(ScrollView, can_focus=True):
    """Tasks grouped by what you do next, drawn from the store.

    The cursor follows its row by key across rebuilds and stays on the same screen line.
    """

    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "board--cursor",
        "board--cursor-blurred",
        "board--bar",
        "board--muted",
        "board--normal",
        "board--bright",
        "board--review",
        "board--work",
        "board--error",
    }
    DEFAULT_CSS = """
    Board {
        overflow-x: hidden;
        scrollbar-size-vertical: 1;
    }
    Board > .board--cursor { background: $panel; }
    Board > .board--cursor-blurred { background: $surface; }
    Board > .board--bar { color: $primary; }
    Board > .board--muted { color: $text-muted; }
    Board > .board--normal { color: $text-normal; }
    Board > .board--bright { color: $foreground; }
    Board > .board--review { color: $warning; }
    Board > .board--work { color: $success; }
    Board > .board--error { color: $error; }
    """

    def __init__(self, store: Store, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.store = store
        self.rows: list[Row] = []
        self.cursor = 0
        self.folded: set[str] = set()
        self.done_open = False
        self.restoring: tuple[str, int] | None = None
        self.tag_width = 0

    def on_mount(self) -> None:
        self.set_interval(AGE_TICK, self.refresh)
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
        self, key: str | None, line: int, folded: Iterable[str], done_open: bool
    ) -> None:
        """Start on `key` at screen `line` once rows arrive; call before the first issues."""
        self.folded, self.done_open = set(folded), done_open
        self.restoring = (key, line) if key else None
        self.rebuild()

    def rebuild(self, select: str | None = None, first_if_gone: bool = False) -> None:
        current = self.row
        key = select or (current.key if current else None)
        line = self.cursor - round(self.scroll_y)
        self.rows = build_rows(
            self.store.issues.values(),
            self.store.agents,
            self.store.workflow,
            self.folded,
            self.done_open,
            self.store.filter,
        )
        self.virtual_size = Size(0, len(self.rows))
        # One tag column for every row, so the titles end in line.
        self.tag_width = max(
            (
                len(self.badge_of(row.issue).tag)
                for row in self.rows
                if isinstance(row, TaskRow)
            ),
            default=0,
        )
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
            self.cursor = self.stop(max(0, min(self.cursor, len(self.rows) - 1)), 1)
        self.refresh()
        self.call_after_refresh(self.place_cursor, line if anchored else None)
        self.publish()

    def stop(self, index: int, direction: int) -> int:
        """The row the cursor lands on at `index`: a gap passes it on, in `direction`."""
        if self.rows and isinstance(self.rows[index], GapRow):
            return index + direction
        return index

    def place_cursor(self, line: int | None) -> None:
        # Rows that arrive with the restore come before the layout that allows
        # scrolling them: force it, still kept within the rows.
        if line is not None:
            self.scroll_to(
                y=self.cursor - line, animate=False, immediate=True, force=True
            )
        self.scroll_to_cursor(force=True)

    def publish(self) -> None:
        self.store.select(self.row.key if self.row else None)

    def move_to(self, index: int, direction: int = 1) -> None:
        if not self.rows:
            return
        index = self.stop(max(0, min(index, len(self.rows) - 1)), direction)
        if index == self.cursor:
            return
        self.cursor = index
        self.refresh()
        self.scroll_to_cursor()
        self.publish()

    def move(self, delta: int) -> None:
        self.move_to(self.cursor + delta, 1 if delta > 0 else -1)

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
                self.rows[step], GroupRow | DoneRow
            ):
                step += direction
            if not 0 <= step < len(self.rows):
                break
            index = step
        self.move_to(index)

    def next_needing(self, direction: int, from_top: bool = False) -> bool:
        """Move to the next task that needs you, wrapping around; False when none shows."""
        if NEEDS_YOU in self.folded:
            self.folded.discard(NEEDS_YOU)
            self.rebuild()
        agents = self.store.agents
        found = [
            index
            for index, row in enumerate(self.rows)
            if isinstance(row, TaskRow)
            and group_of(row.issue, agents.get(row.key), self.store.workflow)
            == NEEDS_YOU
        ]
        if not found:
            return False
        cursor = -1 if from_top else self.cursor
        ahead = [index for index in found if (index - cursor) * direction > 0]
        pool = ahead or found
        self.move_to(pool[0] if direction > 0 else pool[-1])
        return True

    def reveal(self, identifier: str) -> bool:
        """Unfold the task's group and move to it; False when the filter hides it."""
        issue = self.store.issues.get(identifier)
        if issue is None:
            return False
        group = group_of(issue, self.store.agents.get(identifier), self.store.workflow)
        if group == DONE:
            self.done_open = True
        else:
            self.folded.discard(group)
        self.rebuild(select=identifier)
        return self.row is not None and self.row.key == identifier

    def toggle_fold(self) -> None:
        row = self.row
        if isinstance(row, GroupRow):
            self.folded ^= {row.group}
            key = row.key
        elif isinstance(row, DoneRow):
            self.done_open = not self.done_open
            key = row.key
        elif isinstance(row, TaskRow):
            group = group_of(
                row.issue, self.store.agents.get(row.key), self.store.workflow
            )
            if group == DONE:
                self.done_open = False
                key = DONE
            else:
                self.folded.add(group)
                key = f"group:{group}"
        else:
            return
        self.rebuild(key)

    def fold_all(self, fold: bool) -> None:
        """zM folds every group and done; zR opens them all."""
        self.folded = set(GROUPS) if fold else set()
        self.done_open = not fold
        row = self.row
        if fold and isinstance(row, TaskRow):
            group = group_of(
                row.issue, self.store.agents.get(row.key), self.store.workflow
            )
            self.rebuild(DONE if group == DONE else f"group:{group}")
        else:
            self.rebuild()

    def scroll_to_cursor(self, force: bool = False) -> None:
        if self.rows:
            self.scroll_to_region(
                Region(0, self.cursor, 1, 1), animate=False, immediate=True, force=force
            )

    def on_click(self, event: events.Click) -> None:
        offset = event.get_content_offset(self)
        if offset is None:
            return
        index = offset.y + round(self.scroll_y)
        if 0 <= index < len(self.rows) and not isinstance(self.rows[index], GapRow):
            self.move_to(index)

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
        line.append_text(self.render_row(self.rows[index], width - 2))
        line.truncate(width, overflow="ellipsis", pad=True)
        return Strip(line.render(self.app.console), width)

    def style_of(self, tone: str) -> Style:
        return self.get_component_rich_style(f"board--{tone}", partial=True)

    def badge_of(self, issue: Issue) -> Badge:
        job = self.store.agent(issue.identifier)
        return badge(
            issue,
            job.status if job else None,
            self.store.workflow,
            job.error if job else None,
        )

    def render_row(self, row: Row, width: int) -> Text:
        """One row, `width` cells wide, with its right edge on the age column."""
        muted = self.style_of("muted")
        if isinstance(row, GapRow):
            return Text()
        if isinstance(row, GroupRow):
            head = Text.assemble(
                ("▸ " if row.folded else "", muted), (row.group.upper(), muted)
            )
            return self.spread(head, Text(str(row.count), muted), width)
        if isinstance(row, DoneRow):
            return Text(f"{'▾' if row.open else '▸'} {row.count} {DONE}", muted)
        issue = row.issue
        job = self.store.agent(issue.identifier)
        mark = badge(
            issue,
            job.status if job else None,
            self.store.workflow,
            job.error if job else None,
        )
        group = group_of(issue, job.status if job else None, self.store.workflow)
        title_tone = {DONE: "muted", TODO: "normal"}.get(group, "bright")
        head = Text.assemble(
            (mark.glyph, self.style_of(mark.tone)),
            " ",
            (issue.title, self.style_of(title_tone)),
        )
        tail = Text.assemble(
            (mark.tag.rjust(self.tag_width), self.style_of(mark.tag_tone)),
            " ",
            (age(issue.updated_at, time.time()).rjust(AGE_WIDTH), muted),
        )
        return self.spread(head, tail, width)

    @staticmethod
    def spread(head: Text, tail: Text, width: int) -> Text:
        """`head` on the left, cut short to keep two cells before `tail` on the right."""
        room = max(0, width - tail.cell_len - 2)
        head.truncate(room, overflow="ellipsis", pad=True)
        return Text.assemble(head, "  ", tail)
