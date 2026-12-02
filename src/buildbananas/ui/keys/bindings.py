from buildbananas.ui.keys.engine import GLOBAL, KeyBinding
from buildbananas.ui.keys.tokens import parse

BOARD = "board"
DETAIL = "detail"
PANES = (BOARD, DETAIL)


def _bind(
    command: str, scopes: tuple[str, ...], keys: tuple[str, ...], description: str
) -> KeyBinding:
    return KeyBinding(command, scopes, tuple(parse(k) for k in keys), description)


# Replaced by the command registry (PRE-386); the engine reads the same records.
DEFAULT_BINDINGS = [
    _bind("down", PANES, ("j", "<Down>"), "down"),
    _bind("up", PANES, ("k", "<Up>"), "up"),
    _bind("top", PANES, ("gg",), "top, or line [count]"),
    _bind("bottom", PANES, ("G",), "bottom, or line [count]"),
    _bind("half_page_down", PANES, ("<C-d>",), "half page down"),
    _bind("half_page_up", PANES, ("<C-u>",), "half page up"),
    _bind("open", (BOARD,), ("l", "<CR>"), "open task"),
    _bind("back", (DETAIL,), ("h",), "back to board"),
    _bind("focus_board", (GLOBAL,), ("<C-w>h", "<Space>wh"), "board pane"),
    _bind("focus_detail", (GLOBAL,), ("<C-w>l", "<Space>wl"), "detail pane"),
    _bind("next_pane", (GLOBAL,), ("<Tab>",), "next pane"),
    _bind("prev_pane", (GLOBAL,), ("<S-Tab>",), "previous pane"),
    _bind("run", (GLOBAL,), ("s",), "run stage agent"),
    _bind("approve", (GLOBAL,), ("a",), "approve"),
    _bind("reject", (GLOBAL,), ("x",), "send back with a note"),
    _bind("refresh", (GLOBAL,), ("R",), "refresh"),
    _bind("quit", (GLOBAL,), ("q",), "quit"),
]
