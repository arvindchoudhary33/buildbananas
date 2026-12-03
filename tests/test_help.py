from pathlib import Path

from buildbananas.core.commands import COMMANDS
from buildbananas.ui.keys.keymap import default_bindings, load_keymap
from buildbananas.ui.widgets.help_screen import HelpRow, footer, help_sections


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
    assert found["task list"].keys == "<C-w>h / <Space>wh"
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


def test_footer_lists_the_prefixes_from_the_keymap(tmp_path: Path) -> None:
    path = tmp_path / "keymap.toml"
    assert "Pause after g, <C-w>, <Space>, z, y, d or c to see" in footer(
        default_bindings(COMMANDS), path
    )
    path.write_text('[keys]\nrefresh = ["<F5>r"]\n', encoding="utf-8")
    bindings, errors = load_keymap(default_bindings(COMMANDS), path)
    assert errors == []
    assert "Pause after g, <C-w>, <Space>, z, y, d, c or <F5> to see" in footer(
        bindings, path
    )
