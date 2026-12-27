from dataclasses import dataclass
from enum import Enum
from typing import NamedTuple

from buildbananas.core.commands import GLOBAL, PANES, PROMPT, SEARCH, STANDALONE
from buildbananas.ui.keys.tokens import display

COUNT_START = frozenset("123456789")
ESCAPE = "<Esc>"


class Mode(Enum):
    NORMAL = "NORMAL"
    INSERT = "INSERT"
    COMMAND = "COMMAND"
    SEARCH = "SEARCH"
    CONFIRM = "CONFIRM"
    HELP = "HELP"
    CHATS = "CHATS"
    MENU = "MENU"


@dataclass(frozen=True)
class KeyBinding:
    command: str
    scopes: tuple[str, ...]
    sequences: tuple[tuple[str, ...], ...]
    description: str


@dataclass(frozen=True)
class Run:
    command: str
    count: int | None


class Option(NamedTuple):
    key: str
    description: str
    command: str | None


@dataclass(frozen=True)
class Pending:
    options: tuple[Option, ...]


@dataclass(frozen=True)
class Consumed:
    pass


@dataclass(frozen=True)
class PassThrough:
    pass


@dataclass(frozen=True)
class Unbound:
    """Keys that do nothing in this pane; `panes` are where they do something."""

    keys: str
    panes: tuple[str, ...]


Result = Run | Pending | Consumed | PassThrough | Unbound


class KeymapConflict(ValueError):
    pass


def find_conflicts(bindings: list[KeyBinding]) -> list[str]:
    problems: list[str] = []
    for binding in bindings:
        for sequence in binding.sequences:
            if sequence[0] in COUNT_START:
                problems.append(
                    f"{binding.command}: {display(sequence)} starts with a count digit"
                )
    for scope, table in _tables(bindings, problems).items():
        for sequence, binding in table.items():
            for length in range(1, len(sequence)):
                prefix = sequence[:length]
                if prefix in table:
                    problems.append(
                        f"{binding.command}: {display(sequence)} is unreachable, "
                        f"{display(prefix)} runs {table[prefix].command} ({scope})"
                    )
    return list(dict.fromkeys(problems))


class KeyEngine:
    def __init__(self, bindings: list[KeyBinding]) -> None:
        problems = find_conflicts(bindings)
        if problems:
            raise KeymapConflict("; ".join(problems))
        self.bindings = tuple(bindings)
        self._tables = _tables(bindings, [])
        self._search = {
            sequence: binding
            for binding in bindings
            if SEARCH in binding.scopes
            for sequence in binding.sequences
        }
        self._prompt = {
            sequence: binding
            for binding in bindings
            if PROMPT in binding.scopes
            for sequence in binding.sequences
        }
        self.mode = Mode.NORMAL
        self.last = ""
        self._pending: tuple[str, ...] = ()
        self._count = ""

    @property
    def pending(self) -> str:
        return self._count + display(self._pending)

    @property
    def has_prefix(self) -> bool:
        return bool(self._pending)

    def reset(self) -> None:
        self._pending = ()
        self._count = ""

    def enter(self, mode: Mode) -> None:
        self.reset()
        self.mode = mode

    def feed(self, token: str, scope: str | None) -> Result:
        if self.mode is not Mode.NORMAL:
            if token == ESCAPE:
                self.mode = Mode.NORMAL
                return Consumed()
            binding = None
            if self.mode is Mode.SEARCH:
                binding = self._search.get((token,))
            elif self.mode is Mode.INSERT:
                binding = self._prompt.get((token,))
            if binding:
                self.last = display((token,))
                return Run(binding.command, None)
            return PassThrough()

        if token == ESCAPE and self.pending:
            self.reset()
            return Consumed()
        if not self._pending and (
            token in COUNT_START or (token == "0" and self._count)
        ):
            self._count += token
            return Consumed()

        sequence = (*self._pending, token)
        table = self._tables.get(scope or GLOBAL, self._tables[GLOBAL])
        binding = table.get(sequence)
        if binding:
            count = int(self._count) if self._count else None
            self.last = self._count + display(sequence)
            self.reset()
            return Run(binding.command, count)

        options = _next_keys(table, sequence)
        if options:
            self._pending = sequence
            return Pending(options)

        had_prefix = bool(self._pending)
        self.reset()
        panes = tuple(
            pane
            for pane in PANES
            if any(
                bound[: len(sequence)] == sequence
                for bound in self._tables.get(pane, self._tables[GLOBAL])
            )
        )
        # Other keys, such as arrows and Ctrl keys, may still mean something to the widget.
        if had_prefix or panes or len(token) == 1:
            return Unbound(display(sequence), panes)
        return PassThrough()


def _tables(
    bindings: list[KeyBinding], problems: list[str]
) -> dict[str, dict[tuple[str, ...], KeyBinding]]:
    scopes = {GLOBAL} | {scope for b in bindings for scope in b.scopes}
    tables: dict[str, dict[tuple[str, ...], KeyBinding]] = {}
    for scope in scopes:
        table: dict[tuple[str, ...], KeyBinding] = {}
        # Global first so a pane binding for the same keys wins in that pane.
        for layer in (scope,) if scope in STANDALONE else (GLOBAL, scope):
            seen: dict[tuple[str, ...], KeyBinding] = {}
            for binding in bindings:
                if layer not in binding.scopes:
                    continue
                for sequence in binding.sequences:
                    other = seen.get(sequence)
                    if other and other.command != binding.command:
                        problems.append(
                            f"{binding.command}: {display(sequence)} is also "
                            f"bound to {other.command} ({layer})"
                        )
                    seen[sequence] = binding
            table.update(seen)
        tables[scope] = table
    return tables


def _next_keys(
    table: dict[tuple[str, ...], KeyBinding], prefix: tuple[str, ...]
) -> tuple[Option, ...]:
    options: dict[str, Option] = {}
    for sequence, binding in table.items():
        if len(sequence) > len(prefix) and sequence[: len(prefix)] == prefix:
            key = sequence[len(prefix)]
            if len(sequence) == len(prefix) + 1:
                options[key] = Option(key, binding.description, binding.command)
            else:
                options.setdefault(key, Option(key, "+more", None))
    return tuple(options[key] for key in sorted(options))
