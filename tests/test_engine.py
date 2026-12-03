import pytest

from buildbananas.core.commands import COMMANDS, GLOBAL, SEARCH
from buildbananas.ui.keys.engine import (
    Consumed,
    KeyBinding,
    KeyEngine,
    KeymapConflict,
    Mode,
    Option,
    PassThrough,
    Pending,
    Run,
    Unbound,
    find_conflicts,
)
from buildbananas.ui.keys.keymap import default_bindings
from buildbananas.ui.keys.tokens import parse


def bind(command: str, scope: str, *keys: str) -> KeyBinding:
    return KeyBinding(command, (scope,), tuple(parse(k) for k in keys), command)


@pytest.fixture
def engine() -> KeyEngine:
    return KeyEngine(
        [
            bind("down", "board", "j"),
            bind("top", "board", "gg"),
            bind("pane_left", GLOBAL, "<C-w>h"),
            bind("pane_right", GLOBAL, "<C-w>l"),
            bind("refresh", GLOBAL, "R"),
            bind("detail_down", "detail", "j"),
        ]
    )


def feed(engine: KeyEngine, keys: str, scope: str | None = "board") -> list:
    return [engine.feed(token, scope) for token in parse(keys)]


def test_single_key_runs(engine: KeyEngine) -> None:
    assert feed(engine, "j") == [Run("down", None)]
    assert engine.last == "j"


def test_sequence_waits_then_runs(engine: KeyEngine) -> None:
    first, second = feed(engine, "gg")
    assert first == Pending((Option("g", "top", "top"),))
    assert engine.pending == ""
    assert second == Run("top", None)


def test_pending_lists_next_keys(engine: KeyEngine) -> None:
    assert feed(engine, "<C-w>") == [
        Pending(
            (
                Option("h", "pane_left", "pane_left"),
                Option("l", "pane_right", "pane_right"),
            )
        )
    ]
    assert engine.pending == "<C-w>"
    assert engine.has_prefix


def test_count_prefix(engine: KeyEngine) -> None:
    *counting, run = feed(engine, "12j")
    assert counting == [Consumed(), Consumed()]
    assert run == Run("down", 12)
    assert engine.last == "12j"


def test_zero_only_continues_a_count(engine: KeyEngine) -> None:
    assert feed(engine, "0") == [Unbound("0", ())]
    assert feed(engine, "10j")[-1] == Run("down", 10)


def test_count_with_sequence(engine: KeyEngine) -> None:
    assert feed(engine, "3gg")[-1] == Run("top", 3)


def test_digit_inside_a_sequence_cancels(engine: KeyEngine) -> None:
    assert feed(engine, "g5") == [
        Pending((Option("g", "top", "top"),)),
        Unbound("g5", ()),
    ]
    assert engine.pending == ""


def test_unbound_special_key_passes_through(engine: KeyEngine) -> None:
    assert feed(engine, "<Down>") == [PassThrough()]


def test_unbound_typed_key_says_it_does_nothing(engine: KeyEngine) -> None:
    assert feed(engine, "Q") == [Unbound("Q", ())]


def test_key_bound_in_another_pane_says_where(engine: KeyEngine) -> None:
    assert feed(engine, "g", "detail") == [Unbound("g", ("board",))]
    assert engine.pending == ""


def test_wrong_key_after_prefix_is_dropped(engine: KeyEngine) -> None:
    assert feed(engine, "<C-w>x")[-1] == Unbound("<C-w>x", ())
    assert engine.pending == ""
    assert feed(engine, "j") == [Run("down", None)]


def test_escape_cancels_pending(engine: KeyEngine) -> None:
    assert feed(engine, "5<C-w><Esc>")[-1] == Consumed()
    assert engine.pending == ""


def test_escape_without_pending_passes_through(engine: KeyEngine) -> None:
    assert feed(engine, "<Esc>") == [PassThrough()]


def test_scope_selects_bindings(engine: KeyEngine) -> None:
    assert feed(engine, "j", "detail") == [Run("detail_down", None)]
    assert feed(engine, "j", None) == [Unbound("j", ("board", "detail"))]
    assert feed(engine, "R", "detail") == [Run("refresh", None)]


def test_unknown_scope_falls_back_to_global(engine: KeyEngine) -> None:
    assert feed(engine, "R", "chat") == [Run("refresh", None)]
    assert feed(engine, "j", "chat") == [Unbound("j", ("board", "detail"))]


def test_reset_clears_pending(engine: KeyEngine) -> None:
    feed(engine, "4<C-w>")
    engine.reset()
    assert engine.pending == ""
    assert feed(engine, "h")[-1] == Unbound("h", ())


@pytest.mark.parametrize("mode", [Mode.INSERT, Mode.COMMAND])
def test_other_modes_pass_keys_until_escape(engine: KeyEngine, mode: Mode) -> None:
    engine.enter(mode)
    assert engine.mode is mode
    assert feed(engine, "jR") == [PassThrough(), PassThrough()]
    assert feed(engine, "<Esc>") == [Consumed()]
    assert engine.mode is Mode.NORMAL
    assert feed(engine, "j") == [Run("down", None)]


def test_search_runs_only_its_own_keys() -> None:
    engine = KeyEngine(
        [
            bind("quit", GLOBAL, "q"),
            bind("down", "board", "j"),
            bind("search_down", SEARCH, "<C-n>"),
        ]
    )
    engine.enter(Mode.SEARCH)
    assert feed(engine, "qj<C-n>") == [
        PassThrough(),
        PassThrough(),
        Run("search_down", None),
    ]
    assert engine.mode is Mode.SEARCH
    engine.enter(Mode.COMMAND)
    assert feed(engine, "<C-n>") == [PassThrough()]
    engine.enter(Mode.NORMAL)
    assert feed(engine, "<C-n>") == [PassThrough()]
    assert feed(engine, "j", "detail") == [Unbound("j", ("board",))]


def test_scope_binding_shadows_global_for_same_keys() -> None:
    engine = KeyEngine([bind("refresh", GLOBAL, "R"), bind("reload", "board", "R")])
    assert feed(engine, "R", "board") == [Run("reload", None)]
    assert feed(engine, "R", "detail") == [Run("refresh", None)]


@pytest.mark.parametrize(
    ("bindings", "message"),
    [
        ([bind("a", GLOBAL, "g"), bind("b", GLOBAL, "gg")], "unreachable"),
        ([bind("a", GLOBAL, "gg"), bind("b", "board", "g")], "unreachable"),
        ([bind("a", GLOBAL, "x"), bind("b", GLOBAL, "x")], "also bound"),
        ([bind("a", GLOBAL, "5j")], "count digit"),
    ],
)
def test_conflicts_are_rejected(bindings: list[KeyBinding], message: str) -> None:
    with pytest.raises(KeymapConflict, match=message):
        KeyEngine(bindings)


def test_conflict_reported_once() -> None:
    bindings = [
        bind("a", GLOBAL, "x"),
        bind("b", GLOBAL, "x"),
        bind("c", "board", "j"),
        bind("d", "detail", "j"),
    ]
    assert len(find_conflicts(bindings)) == 1


def test_registry_keys_are_valid() -> None:
    assert find_conflicts(default_bindings(COMMANDS)) == []
