from textual.widgets import Static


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

    def show_options(self, prefix: str, options: tuple[tuple[str, str], ...]) -> None:
        width = max(len(key) for key, _ in options)
        lines = [
            f"{prefix}{key.ljust(width)}  {description}" for key, description in options
        ]
        self.update("\n".join(lines))
        self.display = True

    def hide(self) -> None:
        self.display = False
