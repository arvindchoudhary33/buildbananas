from pathlib import Path

from buildbananas.core.commands import COMMANDS
from buildbananas.ui.keys.keymap import default_bindings, load_keymap
from buildbananas.ui.widgets.help_screen import HelpRow, help_sections


def rows(sections) -> dict[str, HelpRow]:
    return {row.description: row for section in sections for row in section.rows}


def test_every_command_once_in_registry_order() -> None:
    sections = help_sections(COMMANDS, default_bindings(COMMANDS))
    assert [s.title for s in sections] == [
        "Move",
        "Panes",
        "Task",
        "Filter",
        "Chat input",
        "App",
    ]
    descriptions = [row.description for s in sections for row in s.rows]
    assert descriptions == [command.description for command in COMMANDS]


def test_row_columns() -> None:
    found = rows(help_sections(COMMANDS, default_bindings(COMMANDS)))
    assert found["down"] == HelpRow("j / <Down>", "down", "", "board, detail, chat")
    assert found["board pane"].keys == "<C-w>h / <Space>wh"
    assert found["send back with a note"].names == ":reject <note>"
    assert found["send back with a note"].where == "everywhere"
    assert found["quit"].names == ":quit, :q"
    assert found["previous group"].where == "board"


def test_shows_keymap_overrides(tmp_path: Path) -> None:
    path = tmp_path / "keymap.toml"
    path.write_text('[keys]\ndown = ["n"]\nhelp = []\n', encoding="utf-8")
    bindings, errors = load_keymap(default_bindings(COMMANDS), path)
    assert errors == []
    found = rows(help_sections(COMMANDS, bindings))
    assert found["down"].keys == "n"
    assert found["help: every command"].keys == "-"
