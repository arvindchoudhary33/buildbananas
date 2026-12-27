import time
from typing import ClassVar

from rich.text import Text
from textual.widgets import Static

from buildbananas.core.models import needs_you
from buildbananas.state.store import Event, Filter, JobEnded, Notice, Store, Sync
from buildbananas.ui.board_rows import stage_name

SYNC_TICK = 30.0
GAP = "   "


def sync_label(sync: Sync, now: float) -> str:
    parts = []
    if sync.source == "cached" and sync.fetched_at is not None:
        saved = time.localtime(sync.fetched_at)
        same_day = saved[:3] == time.localtime(now)[:3]
        parts.append(
            "cached " + time.strftime("%H:%M" if same_day else "%d %b %H:%M", saved)
        )
    elif sync.source == "live" and sync.fetched_at is not None and not sync.refreshing:
        parts.append(f"synced {ago(now - sync.fetched_at)}")
    if sync.refreshing:
        parts.append("↻ refreshing")
    elif sync.error:
        parts.append("offline")
    return " · ".join(parts)


def ago(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"
    return f"{minutes // 60}h ago"


def filter_label(board_filter: Filter, shown: int, total: int) -> str:
    if not board_filter.active:
        return ""
    parts = [f"/{' '.join(board_filter.words)}"] if board_filter.words else []
    if board_filter.stage is not None:
        parts.append(f"stage: {stage_name(board_filter.stage)}")
    parts.append(f"{shown}/{total}")
    return " · ".join(parts)


class StatusLine(Static):
    """The one line at the bottom: mode and selection on the left, app state on the right."""

    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "status-line--mode",
        "status-line--insert",
        "status-line--bright",
        "status-line--accent",
        "status-line--review",
        "status-line--work",
        "status-line--stale",
    }
    DEFAULT_CSS = """
    StatusLine {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    StatusLine > .status-line--mode { background: $border; color: $background; text-style: bold; }
    StatusLine > .status-line--insert { background: $success; color: $background; text-style: bold; }
    StatusLine > .status-line--bright { color: $foreground; }
    StatusLine > .status-line--accent { color: $border; }
    StatusLine > .status-line--review { color: $warning; }
    StatusLine > .status-line--work { color: $success; }
    StatusLine > .status-line--stale { color: $warning; }
    """

    def __init__(self, store: Store) -> None:
        super().__init__(markup=False)
        self.store = store
        self.mode = "NORMAL"
        self.subject = ""
        self.pending = ""
        self.hint = ""

    def on_mount(self) -> None:
        self.unsubscribe = self.store.subscribe(self.on_store)
        self.set_interval(SYNC_TICK, self.refresh)

    def on_unmount(self) -> None:
        self.unsubscribe()

    def on_store(self, event: Event) -> None:
        if not isinstance(event, Notice | JobEnded):
            self.refresh()

    def show_state(self, mode: str, subject: str, pending: str, hint: str = "") -> None:
        self.mode, self.subject, self.pending, self.hint = mode, subject, pending, hint
        self.refresh()

    def style_of(self, tone: str):
        return self.get_component_rich_style(f"status-line--{tone}", partial=True)

    def left(self) -> Text:
        store = self.store
        tone = "insert" if self.mode == "INSERT" else "mode"
        line = Text.assemble((f" {self.mode} ", self.style_of(tone)))
        shown = sum(store.filter.shows(i) for i in store.issues.values())
        chip = filter_label(store.filter, shown, len(store.issues))
        if self.subject:
            line.append(f"  {self.subject}", self.style_of("bright"))
        if chip:
            line.append(f"  {chip}", self.style_of("accent"))
        return line

    def right(self) -> list[tuple[int, Text]]:
        """The right side in order, each part with its rank: a narrow line drops the highest first."""
        store = self.store
        agents = store.agents
        waiting = sum(
            needs_you(issue, agents.get(issue.identifier), store.workflow)
            for issue in store.issues.values()
        )
        running = sum(status in ("queued", "running") for status in agents.values())
        label = sync_label(store.sync, time.time())
        stale = store.sync.source != "live" or store.sync.error is not None
        need = Text(f"● {waiting} need you", self.style_of("review") if waiting else "")
        work = Text(f"◐ {running} running", self.style_of("work") if running else "")
        parts = []
        if self.pending:
            parts.append((0, Text(self.pending, self.style_of("bright"))))
        if self.hint:
            parts.append((5, Text(self.hint)))
        if label:
            parts.append((3, Text(label, self.style_of("stale") if stale else "")))
        parts += [(1, need), (2, work), (4, Text("? help"))]
        return parts

    def render(self) -> Text:
        width = self.content_size.width
        left, parts = self.left(), self.right()
        while True:
            tail = Text(GAP).join(text for _, text in parts)
            if not parts or left.cell_len + len(GAP) + tail.cell_len <= width:
                break
            parts.remove(max(parts, key=lambda part: part[0]))
        line = left.copy()
        if tail:
            line.append(" " * max(1, width - left.cell_len - tail.cell_len))
            line.append_text(tail)
        line.no_wrap = True
        line.overflow = "ellipsis"
        line.end = ""
        return line
