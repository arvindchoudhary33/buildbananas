"""Which Linear team, project and statuses the workflow uses.

They come from the project repo's `.buildbananas/config.toml`, which `:setup`
writes; without it, the defaults below apply. The TUI and each job load it once
when they start, so a changed file takes effect on the next start.
"""

import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_PROJECT = "Agent Workflow Harness"
# What each status does, in the order the config file lists them.
STATUS_ROLES = {
    "new": "a new task, and one whose agent stopped without a handoff",
    "working": "an agent is working on the task",
    "gate": "the task waits for your approval",
    "done": "approving the last stage",
    "canceled": "closing a task",
}
# The Linear status type a closing role needs; the others must stay open.
CLOSING_TYPES = {"done": "completed", "canceled": "canceled"}


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Workflow:
    project: str = DEFAULT_PROJECT
    # None: the project's only team.
    team: str | None = None
    new: str = "Todo"
    working: str = "In Progress"
    gate: str = "In Review"
    done: str = "Done"
    canceled: str = "Canceled"

    def statuses(self) -> dict[str, str]:
        return {role: getattr(self, role) for role in STATUS_ROLES}


_current = Workflow()


def workflow() -> Workflow:
    return _current


def use_workflow(chosen: Workflow) -> None:
    global _current
    _current = chosen


def status_problems(chosen: Workflow, states: Mapping[str, str]) -> list[str]:
    """What is wrong with the statuses, given the team's status names and types."""
    problems = []
    for role, name in chosen.statuses().items():
        kind = states.get(name)
        wanted = CLOSING_TYPES.get(role)
        if kind is None:
            problems.append(f"{chosen.team} has no status {name} (for {role})")
        elif wanted and kind != wanted:
            problems.append(f"{role} must be a {wanted} status, but {name} is {kind}")
        elif not wanted and kind in CLOSING_TYPES.values():
            problems.append(f"{role} must be an open status, but {name} is {kind}")
    open_roles = [role for role in STATUS_ROLES if role not in CLOSING_TYPES]
    names = [getattr(chosen, role) for role in open_roles]
    if len(set(names)) != len(names):
        problems.append(f"{', '.join(open_roles)} must all be different statuses")
    return problems


def parse_config(text: str) -> Workflow:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"Not valid TOML: {error}") from None
    linear = _table(data, "linear", ("team", "project"))
    statuses = _table(data, "statuses", tuple(STATUS_ROLES))
    if unknown := sorted(set(data) - {"linear", "statuses"}):
        raise ConfigError(f"Unknown section: {', '.join(unknown)}")
    if "team" not in linear or "project" not in linear:
        raise ConfigError("[linear] needs both team and project")
    if missing := [role for role in STATUS_ROLES if role not in statuses]:
        raise ConfigError(f"[statuses] is missing {', '.join(missing)}")
    return Workflow(team=linear["team"], project=linear["project"], **statuses)


def render_config(chosen: Workflow) -> str:
    if chosen.team is None:
        raise ConfigError("The config needs a team")
    # A JSON string is a valid TOML basic string.
    lines = [
        "[linear]",
        f"team = {json.dumps(chosen.team, ensure_ascii=False)}",
        f"project = {json.dumps(chosen.project, ensure_ascii=False)}",
        "",
        "[statuses]",
        *(
            f"{role} = {json.dumps(name, ensure_ascii=False)}  # {STATUS_ROLES[role]}"
            for role, name in chosen.statuses().items()
        ),
    ]
    text = "\n".join(lines) + "\n"
    if parse_config(text) != chosen:
        raise ConfigError("A name cannot be written to TOML as given")
    return text


def _table(data: Mapping[str, object], name: str, keys: tuple[str, ...]) -> dict:
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise ConfigError(f"{name} must be a [{name}] section")
    if unknown := sorted(set(table) - set(keys)):
        raise ConfigError(f"Unknown key in [{name}]: {', '.join(unknown)}")
    for key, value in table.items():
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"[{name}] {key} must be a name, got {value!r}")
    return {key: value.strip() for key, value in table.items()}
