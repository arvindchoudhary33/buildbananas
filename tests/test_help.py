from pathlib import Path

import pytest
from rich.console import Console

from buildbananas.core.commands import COMMANDS
from buildbananas.ui.keys.keymap import default_bindings, load_keymap
from buildbananas.ui.widgets.help_screen import (
    HelpRow,
    footer,
    help_sections,
    render_sections,
    search_sections,
    wrap_keys,
)


def rows(sections) -> dict[str, HelpRow]:
    return {row.description: row for section in sections for row in section.rows}


def test_every_command_once_in_registry_order() -> None:
    sections = help_sections(COMMANDS, default_bindings(COMMANDS))
    assert [s.title for s in sections] == [
        "Move",
        "Panes",
        "Workspace",
        "Act",
        "Chat",
        "Find",
        "Other",
    ]
    descriptions = [row.description for s in sections for row in s.rows]
    assert descriptions == [command.description for command in COMMANDS]


def test_row_columns() -> None:
    found = rows(help_sections(COMMANDS, default_bindings(COMMANDS)))
    assert found["down"] == HelpRow("j / <Down>", "down", "", "everywhere")
    assert found["task list"].keys == "<C-w>h / <Space>wh / <Space>1"
    assert found["log tab"] == HelpRow("gl", "log tab", ":log", "everywhere")
    assert found["unfold all"].where == "task list, workspace"
    assert found["next task while typing"].where == "while filtering"
    assert found["send back with a note"].names == ":reject <note>"
    assert found["send back with a note"].where == "everywhere"
    assert found["quit"].names == ":quit, :q"
    assert found["previous group"].where == "task list"


def test_shows_keymap_overrides(tmp_path: Path) -> None:
    path = tmp_path / "keymap.toml"
    path.write_text('[keys]\ndown = ["n"]\nhelp = []\n', encoding="utf-8")
    bindings, errors = load_keymap(default_bindings(COMMANDS), path)
    assert errors == []
    found = rows(help_sections(COMMANDS, bindings))
    assert found["down"].keys == "n"
    assert found["help: every command"].keys == "-"


@pytest.mark.parametrize(
    ("width", "wrapped"),
    [
        (12, "<C-w>l /\n<C-w>k /\n<Space>wl /\n<Space>wk"),
        (18, "<C-w>l / <C-w>k /\n<Space>wl /\n<Space>wk"),
        (40, "<C-w>l / <C-w>k / <Space>wl / <Space>wk"),
    ],
)
def test_key_lists_break_after_the_slash(width: int, wrapped: str) -> None:
    assert wrap_keys("<C-w>l / <C-w>k / <Space>wl / <Space>wk", width) == wrapped
    assert wrap_keys("<C-w>h / <Space>wh", 18) == "<C-w>h / <Space>wh"


@pytest.mark.parametrize(("width", "where"), [(66, False), (80, False), (94, True)])
def test_keys_wrap_so_descriptions_and_names_stay_whole(
    width: int, where: bool
) -> None:
    sections = help_sections(COMMANDS, default_bindings(COMMANDS))
    console = Console(width=width)
    with console.capture() as capture:
        console.print(render_sections(sections, width))
    lines = capture.get().splitlines()
    for row in (row for section in sections for row in section.rows):
        assert any(row.description in line and row.names in line for line in lines)
    assert any("everywhere" in line for line in lines) is where


def test_footer_lists_the_prefixes_from_the_keymap(tmp_path: Path) -> None:
    path = tmp_path / "keymap.toml"
    assert "Pause after g, <C-w>, <Space>, z, d or y to see" in footer(
        default_bindings(COMMANDS), path
    )
    path.write_text('[keys]\nrefresh = ["<F5>r"]\n', encoding="utf-8")
    bindings, errors = load_keymap(default_bindings(COMMANDS), path)
    assert errors == []
    assert "Pause after g, <C-w>, <Space>, z, d, y or <F5> to see" in footer(
        bindings, path
    )


def test_search_keeps_rows_with_every_word() -> None:
    sections = help_sections(COMMANDS, default_bindings(COMMANDS))
    found = search_sections(sections, "Next TAB")
    assert [(s.title, [r.description for r in s.rows]) for s in found] == [
        ("Panes", ["next pane"]),
        ("Workspace", ["next tab"]),
    ]
    assert [r.keys for s in search_sections(sections, "<c-w>o") for r in s.rows] == [
        "f / <C-w>o / <C-w>z / <Space>wo / <Space>wz"
    ]
    assert search_sections(sections, "nothing like this") == []
    assert search_sections(sections, "  ") == sections
