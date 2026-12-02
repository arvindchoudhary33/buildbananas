from textual.widgets import Static

SEPARATOR = " │ "


class ModeLine(Static):
    DEFAULT_CSS = """
    ModeLine {
        height: 1;
        padding: 0 1;
        background: $panel;
        color: $text-muted;
    }
    """

    def __init__(self) -> None:
        super().__init__(markup=False)

    def show_state(
        self,
        mode: str,
        pane: str,
        task: str,
        pending: str,
        last: str,
        tags: list[str],
    ) -> None:
        parts = [mode, pane or "-", task or "-", *tags]
        if pending:
            parts.append(pending)
        if last:
            parts.append(f"last: {last}")
        self.update(SEPARATOR.join(parts))
