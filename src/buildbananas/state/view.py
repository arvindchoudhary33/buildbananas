"""Where you were in the TUI, so a restart opens there again."""

from dataclasses import asdict, dataclass
from pathlib import Path

from buildbananas.state.files import read_json, write_json, xdg_folder

VERSION = 1
FILE = "view.json"


@dataclass(frozen=True)
class View:
    selected: str | None = None
    board_line: int = 0
    folded: tuple[str, ...] = ()
    open_closed: tuple[str, ...] = ()
    tab: int = 0
    detail_scroll: int = 0
    pane: str | None = None
    stage_filter: str | None = None


def default_root() -> Path:
    return xdg_folder("XDG_STATE_HOME", ".local/state")


def load_view(folder: Path) -> View | None:
    data = read_json(folder / FILE, VERSION)
    try:
        return View(
            selected=_optional_str(data["selected"]),
            board_line=int(data["board_line"]),
            folded=tuple(str(s) for s in data["folded"]),
            open_closed=tuple(str(s) for s in data["open_closed"]),
            tab=int(data["tab"]),
            detail_scroll=int(data["detail_scroll"]),
            pane=_optional_str(data["pane"]),
            stage_filter=_optional_str(data.get("stage_filter")),
        )
    except (TypeError, KeyError, ValueError):
        return None


def save_view(folder: Path, view: View) -> None:
    write_json(folder, folder / FILE, VERSION, asdict(view))


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(value)
    return value
