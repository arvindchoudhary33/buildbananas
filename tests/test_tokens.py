import pytest

from buildbananas.ui.keys.tokens import TokenError, from_key, parse


@pytest.mark.parametrize(
    ("key", "character", "token"),
    [
        ("j", "j", "j"),
        ("G", "G", "G"),
        ("left_curly_bracket", "{", "{"),
        ("question_mark", "?", "?"),
        ("space", " ", "<Space>"),
        ("escape", "\x1b", "<Esc>"),
        ("enter", "\r", "<CR>"),
        ("tab", "\t", "<Tab>"),
        ("shift+tab", None, "<S-Tab>"),
        ("ctrl+w", None, "<C-w>"),
        ("ctrl+d", None, "<C-d>"),
        ("down", None, "<Down>"),
        ("f5", None, "<F5>"),
        ("shift+ctrl+x", None, "<C-S-x>"),
    ],
)
def test_from_key(key: str, character: str | None, token: str) -> None:
    assert from_key(key, character) == token


@pytest.mark.parametrize(
    ("sequence", "tokens"),
    [
        ("gg", ("g", "g")),
        ("<C-w>h", ("<C-w>", "h")),
        ("<c-W>h", ("<C-w>", "h")),
        ("<Space>wh", ("<Space>", "w", "h")),
        ("<space>", ("<Space>",)),
        ("<esc>", ("<Esc>",)),
        ("<Enter>", ("<CR>",)),
        ("<s-tab>", ("<S-Tab>",)),
        ("<lt>", ("<",)),
        ("<S-C-x>", ("<C-S-x>",)),
        ("G", ("G",)),
        ("{", ("{",)),
    ],
)
def test_parse(sequence: str, tokens: tuple[str, ...]) -> None:
    assert parse(sequence) == tokens


@pytest.mark.parametrize("sequence", ["", "<C-w", "<Nope>", "<X-a>", "g g", "<>"])
def test_parse_rejects_bad_sequences(sequence: str) -> None:
    with pytest.raises(TokenError):
        parse(sequence)


def test_parsed_and_typed_tokens_agree() -> None:
    assert parse("<C-w>")[0] == from_key("ctrl+w", None)
    assert parse("<S-Tab>")[0] == from_key("shift+tab", None)
    assert parse("<Space>")[0] == from_key("space", " ")
