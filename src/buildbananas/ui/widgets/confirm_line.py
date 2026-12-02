from textual.widgets import Static

ANSWERS = "  y allow · n deny"


class ConfirmLine(Static):
    DEFAULT_CSS = """
    ConfirmLine {
        height: 1;
        padding: 0 1;
        display: none;
        color: $warning;
        text-style: bold;
    }
    """

    def __init__(self) -> None:
        super().__init__(markup=False)

    def ask(self, question: str) -> None:
        self.update(question + ANSWERS)
        self.display = True

    def hide(self) -> None:
        self.display = False
