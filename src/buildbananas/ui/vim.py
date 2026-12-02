"""Vim word and line positions over plain text, as offsets. No Textual here."""

SPACE, WORD, PUNCTUATION = range(3)


def char_class(char: str) -> int:
    if char.isspace():
        return SPACE
    return WORD if char.isalnum() or char == "_" else PUNCTUATION


def line_start(text: str, index: int) -> int:
    return text.rfind("\n", 0, index) + 1


def line_end(text: str, index: int) -> int:
    """The offset of the line's newline, or the end of the text."""
    end = text.find("\n", index)
    return len(text) if end == -1 else end


def last_char(text: str, index: int) -> int:
    """Where Normal mode puts the cursor at the end of the line: on its last character."""
    return max(line_start(text, index), line_end(text, index) - 1)


def next_word_start(text: str, index: int) -> int:
    """`w`: the start of the next word, or the end of the text."""
    size = len(text)
    if index >= size:
        return size
    kind = char_class(text[index])
    if kind != SPACE:
        while index < size and char_class(text[index]) == kind:
            index += 1
    while index < size and text[index].isspace():
        index += 1
    return index


def word_end(text: str, index: int) -> int:
    """`e`: the last character of this word, or of the next one when already there."""
    size = len(text)
    index += 1
    while index < size and text[index].isspace():
        index += 1
    if index >= size:
        return max(0, size - 1)
    kind = char_class(text[index])
    while index + 1 < size and char_class(text[index + 1]) == kind:
        index += 1
    return index


def prev_word_start(text: str, index: int) -> int:
    """`b`: the start of this word, or of the one before when already there."""
    index -= 1
    while index > 0 and text[index].isspace():
        index -= 1
    if index <= 0:
        return 0
    kind = char_class(text[index])
    while index > 0 and char_class(text[index - 1]) == kind:
        index -= 1
    return index


def delete_word_end(text: str, index: int) -> int:
    """Where `dw` stops: the next word, but never past the end of the line."""
    end = next_word_start(text, index)
    newline = text.find("\n", index, end)
    if newline == index:
        return index + 1
    return end if newline == -1 else newline


def change_word_end(text: str, index: int) -> int:
    """Where `cw` stops: the end of this word, keeping the space after it, like `ce`."""
    size = len(text)
    if index >= size or text[index].isspace():
        return delete_word_end(text, index)
    kind = char_class(text[index])
    while index < size and char_class(text[index]) == kind:
        index += 1
    return index


def lines_span(text: str, index: int, count: int) -> tuple[int, int]:
    """The offsets `dd` removes for `count` lines from the cursor's, newline included."""
    start = line_start(text, index)
    end = start
    for _ in range(count):
        end = line_end(text, end)
        if end == len(text):
            break
        end += 1
    if start > 0 and not text[start:end].endswith("\n"):
        # The last line has no newline after it, so the one before it goes.
        start -= 1
    return start, end
