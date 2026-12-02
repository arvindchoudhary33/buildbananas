import pytest

from buildbananas.ui import vim

TEXT = "foo.bar  baz\n\nqux"


@pytest.mark.parametrize(
    ("index", "expected"),
    [(0, 3), (3, 4), (4, 9), (9, 14), (14, 17), (17, 17)],
)
def test_next_word_start(index: int, expected: int) -> None:
    assert vim.next_word_start(TEXT, index) == expected


@pytest.mark.parametrize(
    ("index", "expected"),
    [(0, 2), (2, 3), (3, 6), (6, 11), (11, 16), (16, 16)],
)
def test_word_end(index: int, expected: int) -> None:
    assert vim.word_end(TEXT, index) == expected


@pytest.mark.parametrize(
    ("index", "expected"),
    [(0, 0), (2, 0), (3, 0), (4, 3), (9, 4), (14, 9), (16, 14)],
)
def test_prev_word_start(index: int, expected: int) -> None:
    assert vim.prev_word_start(TEXT, index) == expected


def test_line_positions() -> None:
    assert vim.line_start(TEXT, 10) == 0
    assert vim.line_end(TEXT, 10) == 12
    assert vim.last_char(TEXT, 0) == 11
    assert vim.last_char(TEXT, 13) == 13
    assert vim.line_end(TEXT, 15) == 17


def test_dw_stops_at_the_end_of_the_line() -> None:
    assert vim.delete_word_end(TEXT, 9) == 12
    assert vim.delete_word_end(TEXT, 4) == 9
    assert vim.delete_word_end(TEXT, 12) == 13


def test_cw_keeps_the_space_after_the_word() -> None:
    assert vim.change_word_end(TEXT, 4) == 7
    assert vim.change_word_end(TEXT, 5) == 7
    assert vim.change_word_end(TEXT, 7) == 9


@pytest.mark.parametrize(
    ("text", "index", "count", "span"),
    [
        ("a\nb\nc", 2, 1, (2, 4)),
        ("a\nb\nc", 0, 2, (0, 4)),
        ("a\nb\nc", 4, 1, (3, 5)),
        ("a\nb\nc", 2, 5, (1, 5)),
        ("abc", 1, 1, (0, 3)),
        ("a\n", 2, 1, (1, 2)),
    ],
)
def test_lines_span(text: str, index: int, count: int, span: tuple[int, int]) -> None:
    assert vim.lines_span(text, index, count) == span


@pytest.mark.parametrize(
    ("text", "index", "expected"),
    [("  ab", 3, 2), ("ab", 1, 0), ("x\n\t y", 3, 4), ("   ", 1, 3)],
)
def test_first_non_blank(text: str, index: int, expected: int) -> None:
    assert vim.first_non_blank(text, index) == expected


WORDS = "foo.bar  baz\nqux"


@pytest.mark.parametrize(
    ("index", "inner", "around"),
    [
        (0, (0, 3), (0, 3)),
        (1, (0, 3), (0, 3)),
        (3, (3, 4), (3, 4)),
        (5, (4, 7), (4, 9)),
        (7, (7, 9), (7, 12)),
        (10, (9, 12), (7, 12)),
        (12, (12, 12), (12, 12)),
        (14, (13, 16), (13, 16)),
    ],
)
def test_word_objects(
    index: int, inner: tuple[int, int], around: tuple[int, int]
) -> None:
    assert vim.inner_word(WORDS, index) == inner
    assert vim.a_word(WORDS, index) == around
