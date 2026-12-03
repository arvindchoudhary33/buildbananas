from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.notifications import SeverityLevel
from textual.timer import Timer
from textual.widgets import Static

DONE_SECONDS = 3.0
# Warnings and errors say what to do next, so they stay until read or the next key.
PROBLEM_SECONDS = 8.0


class ToastBar(Horizontal):
    """One toast at a time, bottom right; a new one replaces the old."""

    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "toast--information",
        "toast--warning",
        "toast--error",
    }
    DEFAULT_CSS = """
    ToastBar {
        dock: bottom;
        layer: overlay;
        height: auto;
        margin: 0 1 1 0;
        align-horizontal: right;
        display: none;
    }
    ToastBar > Static {
        width: auto;
        max-width: 80%;
        height: 3;
        padding: 0 1;
        border: round $border-blurred;
        background: $panel;
        color: $foreground;
    }
    ToastBar.-error > Static { border: round $error; }
    ToastBar > .toast--information { color: $success; }
    ToastBar > .toast--warning { color: $warning; }
    ToastBar > .toast--error { color: $error; }
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.message = ""
        self.severity: SeverityLevel = "information"
        self.timer: Timer | None = None

    def compose(self) -> ComposeResult:
        yield Static(markup=False)

    def show(self, message: str, severity: SeverityLevel) -> None:
        self.message, self.severity = message, severity
        dot = self.get_component_rich_style(f"toast--{severity}", partial=True)
        line = Text.assemble(("● ", dot), " ".join(message.split()))
        line.no_wrap, line.overflow = True, "ellipsis"
        self.query_one(Static).update(line)
        self.set_class(severity == "error", "-error")
        self.display = True
        if self.timer:
            self.timer.stop()
        seconds = DONE_SECONDS if severity == "information" else PROBLEM_SECONDS
        self.timer = self.set_timer(seconds, self.hide)

    @property
    def sticky(self) -> bool:
        """A problem is showing, which the next key puts away."""
        return self.display and self.severity != "information"

    def hide(self) -> None:
        if self.timer:
            self.timer.stop()
            self.timer = None
        self.display = False
