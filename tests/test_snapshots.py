"""Screenshots of the layout; update with `uv run pytest --snapshot-update` after checking them."""

from conftest import wait_for
from textual.widgets import Markdown

from buildbananas.ui.app import BuildBananasApp

WIDE = (120, 30)
NARROW = (80, 24)


def settled(app: BuildBananasApp, *keys: str):
    """Press `keys` once the board is loaded, then wait until the detail has drawn."""

    async def run_before(pilot) -> None:
        await wait_for(pilot, lambda: app.board.issue is not None)
        await pilot.press(*keys)
        markdown = app.detail.query_one(Markdown)
        await wait_for(pilot, lambda: not app.detail.loading)
        await wait_for(pilot, lambda: markdown.source == app.detail.content())
        await pilot.pause()

    return run_before


def test_wide_layout(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app))


def test_handoff_tab_in_detail(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, "l", "L"))


def test_folded_stage_and_open_closed_tasks(make_app, snap_compare) -> None:
    app = make_app()
    keys = ("z", "a", "right_curly_bracket", "j", "j", "enter")
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, *keys))


def test_zoomed_board(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=WIDE, run_before=settled(app, "ctrl+w", "o"))


def test_narrow_window_shows_the_detail_alone(make_app, snap_compare) -> None:
    app = make_app()
    assert snap_compare(app, terminal_size=NARROW, run_before=settled(app, "l"))
