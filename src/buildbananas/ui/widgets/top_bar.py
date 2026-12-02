from typing import ClassVar

from rich.text import Text
from textual.widgets import Static


class TopBar(Static):
    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "top-bar--brand",
        "top-bar--review",
        "top-bar--work",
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
    """

    def __init__(self) -> None:
        super().__init__(markup=False)

    def show_counts(self, project: str, waiting: int, running: int) -> None:
        def tone(name: str, active: bool):
            return self.get_component_rich_style(name, partial=True) if active else ""

        self.update(
            Text.assemble(
                ("buildbananas", tone("top-bar--brand", True)),
                f"   {project}   ",
                (f"● {waiting} waiting", tone("top-bar--review", waiting > 0)),
                "   ",
                (f"{running} running", tone("top-bar--work", running > 0)),
                no_wrap=True,
                overflow="ellipsis",
            )
        )
