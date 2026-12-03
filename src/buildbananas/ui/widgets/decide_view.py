from collections.abc import Callable, Sequence
from typing import ClassVar

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, Group, RenderResult
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from buildbananas.core.build_report import FileChange
from buildbananas.ui.decide import MINUS, Card, Section, Step

TONES = ("bright", "normal", "muted", "review", "work", "error", "accent", "faint")
SIGNAL_GAP = "    "
BAR_CELLS = 16
BAR = "━"
ACTION_GAP = "   "
NAME_MARK = "▸ "
NAME_GAP = "  "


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


class DecideView(Vertical):
    """The Decide tab: what the task needs from you, in a few lines.

    Sections fold, with a cursor to pick one; what you unfold stays unfolded for that task.
    """

    DEFAULT_CSS = """
    DecideView { height: auto; }
    DecideView > Toned { height: auto; }
    DecideView > #decide-sections { height: auto; margin-top: 1; }
    DecideView > #decide-text { margin-top: 1; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.card: Card | None = None
        self.key: str | None = None
        self.cursor = 0
        self.opened: dict[tuple[str | None, str], bool] = {}
        self.rows: list[SectionRow] = []

    def compose(self) -> ComposeResult:
        yield Toned(id="decide-head", markup=False)
        yield Vertical(id="decide-sections")
        yield Toned(id="decide-text", markup=False)

    @property
    def sections(self) -> tuple[Section, ...]:
        return self.card.sections if self.card else ()

    def show(self, card: Card | None, key: str | None = None) -> None:
        moved = key != self.key
        if moved:
            self.key, self.cursor = key, 0
        if card == self.card:
            if moved:
                self.mark()
            return
        old = self.sections
        self.card = card
        head = self.query_one("#decide-head", Toned)
        head.update(self.head_of(card, head) if card else "")
        text = self.query_one("#decide-text", Toned)
        text.update(Text(card.text, text.tone("normal")) if card and card.text else "")
        text.display = bool(card and card.text)
        sections = self.sections
        # Another tab shows no card: the cursor waits there for Decide to come back.
        if sections:
            self.cursor = min(self.cursor, len(sections) - 1)
        box = self.query_one("#decide-sections")
        box.display = bool(sections)
        width = max((cell_len(s.name) for s in sections), default=0)
        if [s.name for s in old] == [s.name for s in sections]:
            for row, section in zip(self.rows, sections, strict=True):
                row.set_section(section, width)
            self.mark()
            return
        # Kept here, not queried: removing the old rows finishes later.
        self.rows = [SectionRow(section, width) for section in sections]
        self.mark()
        box.remove_children()
        box.mount_all(self.rows)

    def head_of(self, card: Card, toned: Toned) -> Group:
        tone = toned.tone
        parts: list = [
            Text.assemble(
                (card.verdict, tone(card.tone) + Style(bold=True)),
                (f" · {card.detail}" if card.detail else "", tone("muted")),
            )
        ]
        if card.signals:
            signals = Text(SIGNAL_GAP).join(
                Text(signal.text, tone(signal.tone)) for signal in card.signals
            )
            parts += [Text(), signals]
        if card.steps:
            parts += [
                Text(),
                Text(card.steps_label, tone("muted")),
                steps_table(card.steps, tone),
            ]
        if card.note:
            parts += [
                Text(),
                Text(card.note.label, tone("muted")),
                Quote(Text(card.note.body, tone("normal")), tone("faint")),
            ]
        return Group(*parts)

    def is_open(self, section: Section) -> bool:
        return self.opened.get((self.key, section.name), section.starts_open)

    def mark(self) -> None:
        """Draw each row's fold and the cursor."""
        for index, row in enumerate(self.rows):
            row.set_open(self.is_open(row.section))
            row.set_class(index == self.cursor, "-cursor")

    def move(self, delta: int) -> bool:
        """Move the cursor `delta` sections; False when it is already at that end."""
        rows = self.rows
        cursor = max(0, min(len(rows) - 1, self.cursor + delta))
        if not rows or cursor == self.cursor:
            return False
        self.move_to(cursor)
        return True

    def move_to(self, index: int) -> None:
        rows = self.rows
        if not rows:
            return
        self.cursor = index % len(rows)
        self.mark()
        rows[self.cursor].scroll_visible(animate=False, immediate=True)

    def toggle(self) -> str | None:
        """Fold or unfold the section under the cursor; says why when it cannot."""
        if not self.rows:
            return "Nothing to fold: this view has no sections"
        section = self.rows[self.cursor].section
        if not section.foldable:
            return f"{section.name} shows in full already"
        self.opened[(self.key, section.name)] = not self.is_open(section)
        self.mark()
        return None

    def set_all(self, open_: bool) -> str | None:
        foldable = [section for section in self.sections if section.foldable]
        if not foldable:
            return "Nothing to fold: this view has no sections"
        for section in foldable:
            self.opened[(self.key, section.name)] = open_
        self.mark()
        return None


class SectionRow(Horizontal):
    """One section: a fold mark and the name, then its line; unfolded, the rest below it.

    Two widgets rather than a Rich table, so a long line never squeezes the names.
    """

    DEFAULT_CSS = """
    SectionRow { height: auto; }
    SectionRow > Toned { height: auto; }
    SectionRow > .section-value { width: 1fr; }
    """

    def __init__(self, section: Section, name_width: int) -> None:
        super().__init__()
        self.section = section
        self.name_width = name_width
        self.open = False

    def compose(self) -> ComposeResult:
        yield Toned(classes="section-name", markup=False)
        yield Toned(classes="section-value", markup=False)

    def on_mount(self) -> None:
        self.draw()

    def set_section(self, section: Section, name_width: int) -> None:
        if (section, name_width) != (self.section, self.name_width):
            self.section, self.name_width = section, name_width
            self.draw()

    def set_open(self, open_: bool) -> None:
        if open_ != self.open:
            self.open = open_
            self.draw()

    def draw(self) -> None:
        # Changes before the row mounts wait for on_mount, which comes before is_mounted.
        if not self.children:
            return
        section = self.section
        name = self.query_one(".section-name", Toned)
        value = self.query_one(".section-value", Toned)
        mark = ("▾" if self.open else "▸") if section.foldable else " "
        name.styles.width = len(NAME_MARK) + self.name_width + len(NAME_GAP)
        name.update(Text(f"{mark} {section.name}", name.tone("muted"), no_wrap=True))
        value.update(self.value(value.tone))

    def value(self, tone: Callable[[str], Style]) -> Group:
        section, open_ = self.section, self.open
        if section.changes:
            parts: list = [changes_table(section.changes, tone)]
        elif section.chips and open_:
            parts = [
                Text("  ").join(Text(chip, tone("accent")) for chip in section.chips)
            ]
        elif section.chips:
            parts = [Chips(section.chips, tone("accent"), tone("muted"))]
        else:
            parts = [
                Text(
                    section.line,
                    tone(section.tone),
                    no_wrap=not open_,
                    overflow="ellipsis",
                )
            ]
        if open_ and section.items:
            items = Table.grid(padding=(0, 1, 0, 0))
            items.add_column(no_wrap=True, justify="right")
            items.add_column(ratio=1)
            for number, item in enumerate(section.items, 1):
                items.add_row(
                    Text(f"{number}.", tone("review")), Text(item, tone("normal"))
                )
            parts.append(items)
        if open_ and section.more:
            parts.append(Text(section.more, tone("normal")))
        return Group(*parts)


def steps_table(steps: Sequence[Step], tone: Callable[[str], Style]) -> Table:
    table = Table.grid(padding=(0, 2, 0, 0))
    table.add_column(no_wrap=True)
    table.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
    table.add_column(no_wrap=True, justify="right")
    for step in steps:
        table.add_row(
            Text(step.tool, tone("bright")),
            Text(step.summary, tone("normal")),
            Text(step.ago, tone("muted")),
        )
    return table


def changes_table(changes: Sequence[FileChange], tone: Callable[[str], Style]) -> Table:
    """Each file with its lines added and deleted, and bars to compare them."""
    table = Table.grid(padding=(0, 2, 0, 0))
    table.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
    table.add_column(no_wrap=True, justify="right")
    table.add_column(no_wrap=True, justify="right")
    table.add_column(no_wrap=True, width=BAR_CELLS + 1)
    most = max((c.added or 0) + (c.deleted or 0) for c in changes) or 1
    for change in changes:
        added, deleted = change.added or 0, change.deleted or 0
        bars = Text.assemble(
            (BAR * cells(added, most), tone("work")),
            (BAR * cells(deleted, most), tone("error")),
        )
        table.add_row(
            Text(change.path, tone("accent")),
            Text("bin" if change.added is None else f"+{added}", tone("work")),
            Text(f"{MINUS}{deleted}" if deleted else "", tone("error")),
            bars,
        )
    return table


def cells(lines: int, most: int) -> int:
    """A bar's length out of BAR_CELLS; any change shows at least one cell."""
    return max(1, round(lines / most * BAR_CELLS)) if lines else 0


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
