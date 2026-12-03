from collections.abc import Callable, Iterable, Sequence
from typing import ClassVar

from rich.console import Console, ConsoleOptions, Group, RenderResult
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual.widgets import Static

from buildbananas.ui.decide import Card, Section

TONES = ("bright", "normal", "muted", "review", "work", "error", "accent", "faint")
SIGNAL_GAP = "    "
ACTION_GAP = "   "


class Quote:
    """Text with a bar down its left edge, wrapped to the width it gets."""

    def __init__(self, text: Text, bar: Style) -> None:
        self.text = text
        self.bar = bar

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        for line in self.text.wrap(console, max(1, options.max_width - 2)):
            yield Text.assemble(("▎ ", self.bar), line)


class Chips:
    """As many chips as fit on one line, then how many more there are."""

    def __init__(self, chips: Sequence[str], chip: Style, more: Style) -> None:
        self.chips = chips
        self.chip = chip
        self.more = more

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        line = Text(no_wrap=True, overflow="ellipsis")
        for index, chip in enumerate(self.chips):
            rest = len(self.chips) - index - 1
            tail = len(f"  +{rest}") if rest else 0
            gap = "  " if index else ""
            if (
                line.cell_len + len(gap) + len(chip) + tail > options.max_width
                and index
            ):
                line.append(f"  +{len(self.chips) - index}", self.more)
                break
            line.append(gap)
            line.append(chip, self.chip)
        yield line


class Toned(Static):
    """A Static that styles parts of what it shows by tone."""

    COMPONENT_CLASSES: ClassVar[set[str]] = {f"tone--{tone}" for tone in TONES}
    DEFAULT_CSS = """
    Toned > .tone--bright { color: $foreground; }
    Toned > .tone--normal { color: $text-normal; }
    Toned > .tone--muted { color: $text-muted; }
    Toned > .tone--review { color: $warning; }
    Toned > .tone--work { color: $success; }
    Toned > .tone--error { color: $error; }
    Toned > .tone--accent { color: $border; }
    Toned > .tone--faint { color: $border-blurred; }
    """

    def tone(self, name: str) -> Style:
        return self.get_component_rich_style(f"tone--{name}", partial=True)


class DecideView(Toned):
    """The Decide tab: what the task needs from you, in a few lines."""

    def __init__(self) -> None:
        super().__init__(markup=False)
        self.card: Card | None = None

    def show(self, card: Card | None) -> None:
        if card != self.card:
            self.card = card
            self.update(self.renderable_of(card) if card else "")

    def renderable_of(self, card: Card) -> Group:
        parts: list = [
            Text.assemble(
                (card.verdict, self.tone(card.tone) + Style(bold=True)),
                (f" · {card.detail}" if card.detail else "", self.tone("muted")),
            )
        ]
        if card.signals:
            signals = Text(SIGNAL_GAP).join(
                Text(signal.text, self.tone(signal.tone)) for signal in card.signals
            )
            parts += [Text(), signals]
        if card.note:
            parts += [
                Text(),
                Text(card.note.label, self.tone("muted")),
                Quote(Text(card.note.body, self.tone("normal")), self.tone("faint")),
            ]
        if card.sections:
            parts += [Text(), self.sections(card.sections)]
        if card.text:
            parts += [Text(), Text(card.text, self.tone("normal"))]
        return Group(*parts)

    def sections(self, sections: Iterable[Section]) -> Table:
        table = Table.grid(padding=(0, 2, 0, 0))
        table.add_column(no_wrap=True)
        table.add_column(ratio=1)
        for section in sections:
            table.add_row(Text(section.name, self.tone("muted")), self.value(section))
            for number, item in enumerate(section.items, 1):
                table.add_row(
                    "",
                    Text.assemble(
                        (f"{number}. ", self.tone("review")),
                        (item, self.tone("normal")),
                    ),
                )
        return table

    def value(self, section: Section) -> Text | Chips:
        if section.chips:
            return Chips(section.chips, self.tone("accent"), self.tone("muted"))
        return Text(
            section.line, self.tone(section.tone), no_wrap=True, overflow="ellipsis"
        )


class ActionLine(Toned):
    """The keys that act on the task, under the workspace."""

    DEFAULT_CSS = """
    ActionLine {
        height: auto;
        border-top: solid $border-blurred;
        padding: 0 1;
        color: $text-muted;
    }
    """

    def __init__(
        self, key_for: Callable[[str], str | None], *, id: str | None = None
    ) -> None:
        super().__init__(markup=False, id=id)
        self.key_for = key_for
        self.actions: tuple[tuple[str, str], ...] | None = None

    def show(self, actions: tuple[tuple[str, str], ...]) -> None:
        if actions == self.actions:
            return
        self.actions = actions
        shown = [
            Text.assemble((key, self.tone("accent")), f" {label}")
            for command, label in actions
            if (key := self.key_for(command))
        ]
        self.display = bool(shown)
        self.update(Text(ACTION_GAP).join(shown))
