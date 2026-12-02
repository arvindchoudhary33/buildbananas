import time
from typing import ClassVar

from rich.text import Text
from textual.widgets import Static

from buildbananas.core.jobs import WORKING
from buildbananas.core.models import GATE_STATUS
from buildbananas.state.store import Event, Store, Sync


def sync_label(sync: Sync, now: float) -> str:
    parts = []
    if sync.source == "cached" and sync.fetched_at is not None:
        saved = time.localtime(sync.fetched_at)
        same_day = saved[:3] == time.localtime(now)[:3]
        parts.append(
            "cached " + time.strftime("%H:%M" if same_day else "%d %b %H:%M", saved)
        )
    if sync.refreshing:
        parts.append("refreshing")
    elif sync.error:
        parts.append("offline")
    return " · ".join(parts)


class TopBar(Static):
    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "top-bar--brand",
        "top-bar--review",
        "top-bar--work",
        "top-bar--stale",
    }
    DEFAULT_CSS = """
    TopBar {
        dock: top;
        height: 1;
        padding: 0 1;
        background: $surface;
        color: $text-muted;
    }
    TopBar > .top-bar--brand { color: $foreground; text-style: bold; }
    TopBar > .top-bar--review { color: $warning; text-style: bold; }
    TopBar > .top-bar--work { color: $success; text-style: bold; }
    TopBar > .top-bar--stale { color: $warning; }
    """

    def __init__(self, store: Store, project: str) -> None:
        super().__init__(markup=False)
        self.store = store
        self.project = project

    def on_mount(self) -> None:
        self.unsubscribe = self.store.subscribe(self.on_store)
        self.sync()

    def on_unmount(self) -> None:
        self.unsubscribe()

    def on_store(self, _: Event) -> None:
        self.sync()

    def sync(self) -> None:
        def tone(name: str, active: bool):
            return self.get_component_rich_style(name, partial=True) if active else ""

        store = self.store
        waiting = sum(i.status == GATE_STATUS for i in store.issues.values())
        running = sum(state in WORKING for state in store.busy.values())
        label = sync_label(store.sync, time.time())
        stale = store.sync.source != "live" or store.sync.error is not None
        self.update(
            Text.assemble(
                ("buildbananas", tone("top-bar--brand", True)),
                f"   {self.project}   ",
                (f"● {waiting} waiting", tone("top-bar--review", waiting > 0)),
                "   ",
                (f"{running} running", tone("top-bar--work", running > 0)),
                (f"   {label}" if label else "", tone("top-bar--stale", stale)),
                no_wrap=True,
                overflow="ellipsis",
            )
        )
