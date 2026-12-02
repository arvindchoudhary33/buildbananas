import pytest

from buildbananas.core.commands import (
    COMMANDS,
    GLOBAL,
    Command,
    CommandLineError,
    Context,
    registry_problems,
    resolve,
)
from buildbananas.core.models import Issue

COMMAND_BY_ID = {command.id: command for command in COMMANDS}


def issue(status: str = "Todo", stage: str = "design") -> Issue:
    return Issue(
        "PRE-1", "Task", status, "unstarted", "me", (f"stage: {stage}",), "", "url"
    )


def test_registry_is_valid() -> None:
    assert registry_problems(COMMANDS) == []


@pytest.mark.parametrize(
    ("commands", "message"),
    [
        (
            (
                Command("a", "app", (GLOBAL,), (), "a"),
                Command("a", "app", (GLOBAL,), (), "b"),
            ),
            "duplicate id",
        ),
        (
            (
                Command("a", "app", (GLOBAL,), (), "a", ("go",)),
                Command("b", "app", (GLOBAL,), (), "b", ("go",)),
            ),
            ":go is also a",
        ),
        ((Command("a", "app", (GLOBAL,), (), "a", ("two words",)),), "bad name"),
    ],
)
def test_registry_problems(commands: tuple[Command, ...], message: str) -> None:
    assert any(message in problem for problem in registry_problems(commands))


@pytest.mark.parametrize(
    ("text", "command", "arg"),
    [
        ("approve", "approve", None),
        ("  ap  ", "approve", None),
        ("q", "quit", None),
        ("qu", "quit", None),
        ("reject needs tests", "reject", "needs tests"),
        ("rej   spaced   note ", "reject", "spaced   note"),
    ],
)
def test_resolve(text: str, command: str, arg: str | None) -> None:
    resolved, resolved_arg = resolve(COMMANDS, text)
    assert (resolved.id, resolved_arg) == (command, arg)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "Type a command"),
        ("nope", "Not a command: nope"),
        ("r", "ambiguous: run, reject, refresh"),
        ("approve now", "approve takes no argument"),
    ],
)
def test_resolve_errors(text: str, message: str) -> None:
    with pytest.raises(CommandLineError, match=message):
        resolve(COMMANDS, text)


def test_run_availability(tmp_path) -> None:
    run = COMMAND_BY_ID["run"].available
    repo = str(tmp_path)
    assert run(Context()) == "No task selected"
    assert run(Context(issue(), repo, {})) is None
    assert run(Context(issue(status="In Progress"), repo, {})) is None
    assert "BUILDBANANAS_REPO" in (run(Context(issue(), None, {})) or "")
    assert "already has an agent" in (
        run(Context(issue(), repo, {"PRE-1": "running"})) or ""
    )
    assert "design and build" in (run(Context(issue(stage="verify"), repo, {})) or "")
    assert "approve or reject" in (
        run(Context(issue(status="In Review"), repo, {})) or ""
    )


@pytest.mark.parametrize("command", ["approve", "reject"])
def test_gate_availability(command: str) -> None:
    available = COMMAND_BY_ID[command].available
    assert available(Context()) == "No task selected"
    assert available(Context(issue(status="In Review"))) is None
    assert "not waiting at a gate" in (available(Context(issue())) or "")
    assert "no stage label" in (available(Context(issue("In Review", "-"))) or "")
