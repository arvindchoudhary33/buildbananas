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
# The stages a project can run, in order; its config picks which of them it does.
STAGE_NAMES = ("design", "build", "verify")
# Where a task waits for your approval; a stage not listed hands on to the next
# one straight away.
DEFAULT_GATES = ("design", "verify")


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
    stages: tuple[str, ...] = STAGE_NAMES
    gates: tuple[str, ...] = DEFAULT_GATES

    def first_stage(self) -> str:
        return self.stages[0]

    def next_stage(self, stage: str) -> str | None:
        """The stage after `stage`, or None at the last one or for an unknown stage."""
        if stage not in self.stages:
            return None
        position = self.stages.index(stage) + 1
        return self.stages[position] if position < len(self.stages) else None

    def runs_on(self, stage: str) -> str | None:
        """The stage a stage hands on to without waiting for approval."""
        return None if stage in self.gates else self.next_stage(stage)

    def sent_back_to(self, stage: str) -> str:
        """Sending a stage back reworks the ungated stages that ran into it."""
        back = stage
        while (
            back in self.stages
            and (position := self.stages.index(back)) > 0
            and (self.stages[position - 1] not in self.gates)
        ):
            back = self.stages[position - 1]
        return back

    def statuses(self) -> dict[str, str]:
        return {role: getattr(self, role) for role in STATUS_ROLES}


def pipeline_problems(stages: tuple[str, ...], gates: tuple[str, ...]) -> list[str]:
    problems = []
    if not stages:
        return ["stages needs at least one stage"]
    unknown = [stage for stage in stages if stage not in STAGE_NAMES]
    if unknown:
        problems.append(
            f"unknown stage {', '.join(unknown)} (one of {', '.join(STAGE_NAMES)})"
        )
    elif len(set(stages)) != len(stages):
        problems.append("stages lists a stage twice")
    elif list(stages) != [stage for stage in STAGE_NAMES if stage in stages]:
        problems.append(f"stages must be in the order {', '.join(STAGE_NAMES)}")
    if not set(gates) <= set(stages):
        outside = sorted(set(gates) - set(stages))
        problems.append(f"gates lists {', '.join(outside)}, which does not run")
    if stages[-1] not in gates:
        problems.append(f"the last stage, {stages[-1]}, must be a gate")
    return problems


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
    pipeline = _pipeline(data)
    linear = _table(data, "linear", ("team", "project"))
    statuses = _table(data, "statuses", tuple(STATUS_ROLES))
    if unknown := sorted(set(data) - {"linear", "statuses", "pipeline"}):
        raise ConfigError(f"Unknown section: {', '.join(unknown)}")
    if "team" not in linear or "project" not in linear:
        raise ConfigError("[linear] needs both team and project")
    if missing := [role for role in STATUS_ROLES if role not in statuses]:
        raise ConfigError(f"[statuses] is missing {', '.join(missing)}")
    return Workflow(
        team=linear["team"], project=linear["project"], **statuses, **pipeline
    )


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
    if (chosen.stages, chosen.gates) != (STAGE_NAMES, DEFAULT_GATES):
        lines += [
            "",
            "[pipeline]",
            f"stages = {json.dumps(list(chosen.stages))}",
            f"gates = {json.dumps(list(chosen.gates))}",
        ]
    text = "\n".join(lines) + "\n"
    if parse_config(text) != chosen:
        raise ConfigError("A name cannot be written to TOML as given")
    return text


def _pipeline(data: Mapping[str, object]) -> dict[str, tuple[str, ...]]:
    table = data.get("pipeline", {})
    if not isinstance(table, dict):
        raise ConfigError("pipeline must be a [pipeline] section")
    if unknown := sorted(set(table) - {"stages", "gates"}):
        raise ConfigError(f"Unknown key in [pipeline]: {', '.join(unknown)}")
    chosen: dict[str, tuple[str, ...]] = {}
    for key, value in table.items():
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"[pipeline] {key} must be a list of stage names")
        chosen[key] = tuple(value)
    stages = chosen.get("stages", STAGE_NAMES)
    gates = chosen.get("gates", DEFAULT_GATES if stages == STAGE_NAMES else ())
    if "gates" not in chosen and stages != STAGE_NAMES:
        raise ConfigError("[pipeline] needs gates when it changes the stages")
    if problems := pipeline_problems(stages, gates):
        raise ConfigError(f"[pipeline] {problems[0]}")
    return {"stages": stages, "gates": gates}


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
