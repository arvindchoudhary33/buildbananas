"""Key tokens in vim notation: `j`, `G`, `{`, `<C-w>`, `<Space>`, `<S-Tab>`."""

NAMED_KEYS = {
    "space": "Space",
    "escape": "Esc",
    "enter": "CR",
    "tab": "Tab",
    "backspace": "BS",
    "delete": "Del",
    "insert": "Insert",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    **{f"f{n}": f"F{n}" for n in range(1, 13)},
}
MODIFIERS = {"ctrl": "C", "shift": "S", "alt": "M", "meta": "M"}

_SPELLINGS = (
    NAMED_KEYS
    | {name.lower(): name for name in NAMED_KEYS.values()}
    | {
        "esc": "Esc",
        "return": "CR",
        "lt": "<",
    }
)
_MODIFIER_ORDER = "CMS"


class TokenError(ValueError):
    pass


def from_key(key: str, character: str | None) -> str:
    """Token for a Textual key event's `key` and `character`."""
    if "+" not in key and key != "space" and _is_text(character):
        return character
    *modifiers, base = key.split("+")
    name = NAMED_KEYS.get(base, base)
    prefix = "".join(f"{MODIFIERS.get(m, m)}-" for m in _sort_modifiers(modifiers))
    if not prefix and len(name) == 1:
        return name
    return f"<{prefix}{name}>"


def parse(sequence: str) -> tuple[str, ...]:
    """Split `<C-w>h` into `("<C-w>", "h")`; raises TokenError on bad input."""
    tokens: list[str] = []
    index = 0
    while index < len(sequence):
        char = sequence[index]
        if char != "<":
            if char.isspace():
                raise TokenError(f"Write a space as <Space> in {sequence!r}")
            tokens.append(char)
            index += 1
            continue
        end = sequence.find(">", index + 1)
        if end == -1:
            raise TokenError(f"Unclosed '<' in {sequence!r}")
        tokens.append(_parse_bracketed(sequence[index + 1 : end], sequence))
        index = end + 1
    if not tokens:
        raise TokenError("Empty key sequence")
    return tuple(tokens)


def display(tokens: tuple[str, ...]) -> str:
    return "".join(tokens)


def _parse_bracketed(inner: str, sequence: str) -> str:
    *modifiers, base = inner.split("-") if inner != "-" else ["-"]
    if not base:
        raise TokenError(f"Bad key <{inner}> in {sequence!r}")
    codes = []
    for modifier in modifiers:
        code = modifier.upper()
        if code not in _MODIFIER_ORDER:
            raise TokenError(f"Unknown modifier {modifier!r} in {sequence!r}")
        codes.append(code)
    if len(base) == 1:
        # Terminals send Ctrl+letter without case, so <C-W> means <C-w>.
        name = base.lower() if "C" in codes else base
    elif base.lower() in _SPELLINGS:
        name = _SPELLINGS[base.lower()]
    else:
        raise TokenError(f"Unknown key <{inner}> in {sequence!r}")
    if not codes:
        return name if len(name) == 1 else f"<{name}>"
    prefix = "".join(
        f"{code}-" for code in sorted(set(codes), key=_MODIFIER_ORDER.index)
    )
    return f"<{prefix}{name}>"


def _sort_modifiers(modifiers: list[str]) -> list[str]:
    order = {"ctrl": 0, "alt": 1, "meta": 1, "shift": 2}
    return sorted(modifiers, key=lambda m: order.get(m, 3))


def _is_text(character: str | None) -> bool:
    return character is not None and len(character) == 1 and character.isprintable()
