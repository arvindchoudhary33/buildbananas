from pathlib import Path

import pytest

from buildbananas.core.commands import COMMANDS
from buildbananas.ui.keys.keymap import default_bindings, default_path, load_keymap
from buildbananas.ui.keys.tokens import parse

DEFAULT_BINDINGS = default_bindings(COMMANDS)


def sequences(bindings: list, command: str) -> tuple:
    return next(b.sequences for b in bindings if b.command == command)


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "keymap.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_file_keeps_defaults(tmp_path: Path) -> None:
    bindings, errors = load_keymap(DEFAULT_BINDINGS, tmp_path / "none.toml")
    assert bindings == DEFAULT_BINDINGS
    assert errors == []


def test_override_replaces_sequences(tmp_path: Path) -> None:
    path = write(tmp_path, '[keys]\ndown = ["n", "<C-n>"]\n')
    bindings, errors = load_keymap(DEFAULT_BINDINGS, path)
    assert errors == []
    assert sequences(bindings, "down") == (parse("n"), parse("<C-n>"))
    assert sequences(bindings, "up") == sequences(DEFAULT_BINDINGS, "up")


def test_empty_list_unbinds(tmp_path: Path) -> None:
    bindings, errors = load_keymap(
        DEFAULT_BINDINGS, write(tmp_path, "[keys]\nquit = []\n")
    )
    assert errors == []
    assert sequences(bindings, "quit") == ()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[keys]\nnope = ["n"]\n', "unknown command"),
        ('[keys]\ndown = "n"\n', "must be a list"),
        ('[keys]\ndown = ["<Nope>"]\n', "Unknown key"),
        ('[keys]\ndown = ["g"]\n', "kept its default"),
        ('[keys]\nrefresh = ["a"]\n', "kept its default"),
    ],
)
def test_bad_entry_keeps_default(tmp_path: Path, text: str, message: str) -> None:
    bindings, errors = load_keymap(DEFAULT_BINDINGS, write(tmp_path, text))
    assert len(errors) == 1
    assert message in errors[0]
    assert bindings == DEFAULT_BINDINGS


def test_good_entries_survive_a_bad_one(tmp_path: Path) -> None:
    path = write(tmp_path, '[keys]\nnope = ["n"]\nrefresh = ["<C-r>"]\n')
    bindings, errors = load_keymap(DEFAULT_BINDINGS, path)
    assert len(errors) == 1
    assert sequences(bindings, "refresh") == (parse("<C-r>"),)


@pytest.mark.parametrize("text", ["[keys\n", "keys = 1\n"])
def test_broken_file_keeps_defaults(tmp_path: Path, text: str) -> None:
    bindings, errors = load_keymap(DEFAULT_BINDINGS, write(tmp_path, text))
    assert bindings == DEFAULT_BINDINGS
    assert len(errors) == 1


def test_default_path_follows_xdg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert default_path() == tmp_path / "buildbananas" / "keymap.toml"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert default_path() == Path.home() / ".config" / "buildbananas" / "keymap.toml"
