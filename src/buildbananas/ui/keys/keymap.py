import os
import tomllib
from dataclasses import replace
from pathlib import Path

from buildbananas.core.commands import Command
from buildbananas.ui.keys.engine import KeyBinding, find_conflicts
from buildbananas.ui.keys.tokens import TokenError, parse


def default_path() -> Path:
    config = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config) / "buildbananas" / "keymap.toml"


def default_bindings(commands: tuple[Command, ...]) -> list[KeyBinding]:
    return [
        KeyBinding(c.id, c.scopes, tuple(parse(k) for k in c.keys), c.description)
        for c in commands
    ]


def load_keymap(
    defaults: list[KeyBinding], path: Path
) -> tuple[list[KeyBinding], list[str]]:
    """Apply `[keys]` overrides from `path`; a bad entry keeps its default."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return list(defaults), []
    except OSError as error:
        return list(defaults), [f"Could not read {path}: {error}"]
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return list(defaults), [f"{path}: {error}"]

    keys = data.get("keys", {})
    if not isinstance(keys, dict):
        return list(defaults), [f"{path}: [keys] must be a table"]

    bindings = list(defaults)
    index = {binding.command: i for i, binding in enumerate(bindings)}
    errors: list[str] = []
    for command, value in keys.items():
        if command not in index:
            errors.append(f"{path}: unknown command {command!r}")
            continue
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            errors.append(f"{path}: {command} must be a list of key strings")
            continue
        try:
            sequences = tuple(parse(v) for v in value)
        except TokenError as error:
            errors.append(f"{path}: {command}: {error}")
            continue
        candidate = list(bindings)
        candidate[index[command]] = replace(
            bindings[index[command]], sequences=sequences
        )
        conflicts = find_conflicts(candidate)
        if conflicts:
            errors.append(f"{path}: {command} kept its default keys: {conflicts[0]}")
            continue
        bindings = candidate
    return bindings, errors
