from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Input, Static

from buildbananas.core.commands import (
    GLOBAL,
    PANE_NAMES,
    PANES,
    PROMPT,
    SEARCH,
    Command,
)
from buildbananas.ui.keys.engine import KeyBinding
from buildbananas.ui.keys.tokens import display

CLOSE_HINT = "/ search · j/k scroll · q, Esc or ? closes"
NO_MATCH = "No key matches. Esc clears the search."
KEYS_MAX_WIDTH = 22
KEYS_MIN_WIDTH = 12
COLUMN_GAP = 2
KEYS_SEPARATOR = " / "
KEYS_BREAK = " /"


@dataclass(frozen=True)
class HelpRow:
    keys: str
    description: str
    names: str
    where: str


@dataclass(frozen=True)
class HelpSection:
    title: str
    rows: tuple[HelpRow, ...]


def help_sections(
    commands: Sequence[Command], bindings: Sequence[KeyBinding]
) -> list[HelpSection]:
    """Registry order and groups, with the keys the engine really uses."""
    keys = {binding.command: binding.sequences for binding in bindings}
    groups: dict[str, list[HelpRow]] = {}
    for command in commands:
        groups.setdefault(command.group, []).append(
            HelpRow(
                keys=KEYS_SEPARATOR.join(display(s) for s in keys.get(command.id, ()))
                or "-",
                description=command.description,
                names=_names(command),
                where=_where(command.scopes),
            )
        )
    return [
        HelpSection(group.capitalize(), tuple(rows)) for group, rows in groups.items()
    ]


def _names(command: Command) -> str:
    names = ", ".join(f":{name}" for name in command.names)
    return f"{names} <{command.arg}>" if names and command.arg else names


def _where(scopes: tuple[str, ...]) -> str:
    if GLOBAL in scopes or set(PANES) <= set(scopes):
        return "everywhere"
    typing = {SEARCH: "while filtering", PROMPT: "while typing in the chat"}
    return ", ".join(PANE_NAMES.get(s, typing.get(s, s)) for s in scopes)


def search_sections(sections: Sequence[HelpSection], text: str) -> list[HelpSection]:
    """The rows that hold every word of `text` in their keys, description or names."""
    words = text.lower().split()

    def found(row: HelpRow) -> bool:
        haystack = f"{row.keys} {row.description} {row.names} {row.where}".lower()
        return all(word in haystack for word in words)

    kept = (
        HelpSection(section.title, tuple(filter(found, section.rows)))
        for section in sections
    )
    return [section for section in kept if section.rows]


def prefixes(bindings: Sequence[KeyBinding]) -> list[str]:
    """The keys that start longer sequences, in registry order."""
    found = (s[0] for b in bindings for s in b.sequences if len(s) > 1)
    return list(dict.fromkeys(found))


def footer(bindings: Sequence[KeyBinding], keymap_path: Path) -> str:
    lines = ["Counts: type digits before a key, e.g. 5j"]
    if keys := prefixes(bindings):
        start = ", ".join(keys[:-1])
        listed = f"{start} or {keys[-1]}" if start else keys[0]
        lines.append(f"Pause after {listed} to see what can follow")
    lines.append(f"Change keys in {_short(keymap_path)}")
    return "\n".join(lines)


def _short(path: Path) -> str:
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def wrap_keys(keys: str, width: int) -> str:
    """Break between key sequences, each line but the last ending in " /"."""
    parts = keys.split(KEYS_SEPARATOR)
    lines: list[str] = []
    for index, part in enumerate(parts):
        joined = f"{lines[-1]}{KEYS_SEPARATOR}{part}" if lines else ""
        trailing = len(KEYS_BREAK) if index < len(parts) - 1 else 0
        if lines and len(joined) + trailing <= width:
            lines[-1] = joined
        else:
            lines.append(part)
    return f"{KEYS_BREAK}\n".join(lines)


def render_sections(sections: Sequence[HelpSection], width: int) -> Table:
    # One table so the columns line up across sections. Cells are Text because
    # Rich reads a plain string as markup and would drop "[count]".
    table = Table(
        box=None, show_header=False, pad_edge=False, padding=(0, COLUMN_GAP, 0, 0)
    )
    rows = [row for section in sections for row in section.rows]
    # Long key lists wrap at " / " into what is left, so the other columns stay whole.
    left = width - sum(
        max(len(text) for text in column) + COLUMN_GAP
        for column in ([r.description for r in rows], [r.names for r in rows])
    )
    where_width = max(len(row.where) for row in rows) + COLUMN_GAP
    where = left - where_width >= KEYS_MIN_WIDTH
    if where:
        left -= where_width
    keys_width = max(KEYS_MIN_WIDTH, min(KEYS_MAX_WIDTH, left))
    table.add_column(max_width=keys_width)
    table.add_column()
    table.add_column(no_wrap=True)
    if where:
        table.add_column(no_wrap=True, style="dim")
    for index, section in enumerate(sections):
        if index:
            table.add_row()
        table.add_row(Text(section.title, style="bold underline"))
        for row in section.rows:
            cells = [
                Text(wrap_keys(row.keys, keys_width), style="bold"),
                Text(row.description),
                Text(row.names),
            ]
            table.add_row(*cells, *([Text(row.where)] if where else []))
    return table


class HelpTable(Widget):
    DEFAULT_CSS = "HelpTable { height: auto; }"

    def __init__(self, sections: Sequence[HelpSection]) -> None:
        super().__init__()
        self.sections = sections

    def show(self, sections: Sequence[HelpSection]) -> None:
        self.sections = sections
        self.refresh(layout=True)

    def render(self) -> Table | Text:
        if not self.sections:
            return Text(NO_MATCH, style="dim")
        return render_sections(self.sections, self.size.width)


class HelpScreen(ModalScreen[None]):
    AUTO_FOCUS = "#help-body"
    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    #help-box {
        width: 100;
        max-width: 90%;
        height: 90%;
        padding: 0 2;
        border: round $accent;
        border-title-color: $accent;
        border-title-style: bold;
        background: $surface;
    }
    #help-body { height: 1fr; }
    #help-search { height: 1; margin-bottom: 1; display: none; }
    #help-search > Static { width: 1; color: $accent; }
    #help-search > Input { width: 1fr; }
    #help-footer { height: auto; margin-top: 1; color: $text-muted; }
    """
    BINDINGS: ClassVar = [
        Binding("j,down", "scroll(1)", show=False),
        Binding("k,up", "scroll(-1)", show=False),
        Binding("ctrl+d", "half_page(1)", show=False),
        Binding("ctrl+u", "half_page(-1)", show=False),
        Binding("g,home", "top", show=False),
        Binding("G,end", "bottom", show=False),
        Binding("slash", "search", show=False),
        Binding("escape", "back", show=False),
        Binding("q,question_mark", "close", show=False),
    ]

    def __init__(self, sections: Sequence[HelpSection], footer: str) -> None:
        super().__init__()
        self.sections = sections
        self.footer = footer

    def compose(self) -> ComposeResult:
        with Vertical(id="help-box") as help_box:
            help_box.border_title = "Help"
            help_box.border_subtitle = CLOSE_HINT
            with Horizontal(id="help-search"):
                yield Static("/", markup=False)
                yield Input(compact=True, select_on_focus=False)
            with VerticalScroll(id="help-body"):
                yield HelpTable(self.sections)
            yield Static(self.footer, id="help-footer", markup=False)

    @property
    def body(self) -> VerticalScroll:
        return self.query_one("#help-body", VerticalScroll)

    @property
    def search(self) -> Input:
        return self.query_one("#help-search Input", Input)

    @property
    def query_text(self) -> str:
        return self.search.value.strip()

    def action_search(self) -> None:
        self.query_one("#help-search").display = True
        self.search.focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.query_one(HelpTable).show(search_sections(self.sections, event.value))
        self.body.scroll_home(animate=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if not self.query_text:
            self.end_search()
            return
        # Keeps the rows found, and j/k scroll them again.
        self.set_focus(None)

    def end_search(self) -> None:
        self.search.value = ""
        self.query_one("#help-search").display = False
        self.set_focus(None)

    def action_back(self) -> None:
        """Esc clears the search first, then closes."""
        if self.search.has_focus or self.query_text:
            self.end_search()
        else:
            self.dismiss(None)

    def action_scroll(self, lines: int) -> None:
        self.body.scroll_relative(y=lines, animate=False)

    def action_half_page(self, direction: int) -> None:
        height = self.body.scrollable_content_region.height
        self.body.scroll_relative(y=direction * max(1, height // 2), animate=False)

    def action_top(self) -> None:
        self.body.scroll_home(animate=False)

    def action_bottom(self) -> None:
        self.body.scroll_end(animate=False)

    def action_close(self) -> None:
        self.dismiss(None)
