from collections.abc import Container

from rich.text import Text
from textual.widgets import Static

from buildbananas.ui.keys.engine import Option


class WhichKey(Static):
    DEFAULT_CSS = """
    WhichKey {
        dock: bottom;
        layer: overlay;
        width: 100%;
        height: auto;
        margin-bottom: 1;
        padding: 0 1;
        background: $panel;
        border-top: solid $accent;
        display: none;
    }
    """

    def __init__(self) -> None:
        super().__init__(markup=False)

    def show_options(
        self, prefix: str, options: tuple[Option, ...], unavailable: Container[str]
    ) -> None:
        width = max(len(option.key) for option in options)
        text = Text()
        for index, option in enumerate(options):
            if index:
                text.append("\n")
            text.append(
                f"{prefix}{option.key.ljust(width)}  {option.description}",
                style="dim" if option.command in unavailable else "",
            )
        self.update(text)
        self.display = True

    def hide(self) -> None:
        self.display = False
