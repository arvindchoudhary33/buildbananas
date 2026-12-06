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
        ((Command("a", "app", (GLOBAL,), (), "a"),), "a: has no : name"),
        ((Command("down", "move", (GLOBAL,), (), "a", ("d",)),), "is key only"),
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
        ("new Fix the login", "new_task", "Fix the login"),
        ("close-task", "close_task", None),
        ("close", "close_chat", None),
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


def test_approve_stops_at_the_last_stage() -> None:
    available = COMMAND_BY_ID["approve"].available
    assert available(Context(issue("In Review", "verify"))) == (
        "Verify is the last stage. Marking Done is up to you."
    )
    assert (
        COMMAND_BY_ID["reject"].available(Context(issue("In Review", "verify"))) is None
    )


def test_writes_ask_first() -> None:
    asking = {command.id for command in COMMANDS if command.confirm}
    assert asking == {
        "run",
        "cancel",
        "approve",
        "reject",
        "post",
        "comment",
        "new_task",
        "close_task",
        "quit",
    }


@pytest.mark.parametrize(
    ("command", "task", "arg", "question"),
    [
        ("run", issue(), None, "Run the designer on PRE-1? Sets In Progress."),
        (
            "run",
            issue(stage="build"),
            None,
            "Run the builder on PRE-1? Sets In Progress.",
        ),
        (
            "approve",
            issue("In Review", "build"),
            None,
            "Approve PRE-1: build → verify, status In Progress?",
        ),
        (
            "reject",
            issue("In Review"),
            None,
            "Send PRE-1 back to design with this note:",
        ),
        (
            "reject",
            issue("In Review"),
            "needs tests",
            'Send PRE-1 back to design with "needs tests"?',
        ),
        ("new_task", None, None, "New design task, Todo, titled:"),
        ("new_task", None, "Fix it", 'New design task, Todo: "Fix it"?'),
        ("close_task", issue(), None, "Close PRE-1? Sets Canceled."),
        ("quit", None, None, "Quit buildbananas? Agents keep running."),
    ],
)
def test_questions(
    command: str, task: Issue | None, arg: str | None, question: str
) -> None:
    confirm = COMMAND_BY_ID[command].confirm
    assert confirm is not None
    assert confirm(Context(task), arg) == question


def test_closing_a_task_says_it_closes_its_chat() -> None:
    confirm = COMMAND_BY_ID["close_task"].confirm
    assert confirm is not None
    assert confirm(Context(issue(), chat="PRE-1"), None) == (
        "Close PRE-1? Closes its chat and sets Canceled."
    )


def test_new_task_needs_nothing() -> None:
    assert COMMAND_BY_ID["new_task"].available(Context()) is None


def test_close_availability() -> None:
    close = COMMAND_BY_ID["close_task"].available
    assert close(Context()) == "No task selected"
    assert close(Context(issue())) is None
    assert close(Context(issue(status="In Review"))) is None
    assert close(Context(issue(), jobs={"PRE-1": "running"})) == (
        "PRE-1 has an agent running: stop it first (X)"
    )
    assert close(Context(issue(), chat="PRE-1")) is None
    done = Issue("PRE-1", "Task", "Canceled", "canceled", "me", (), "", "u")
    assert close(Context(done)) == "PRE-1 is Canceled"


def test_chat_availability(tmp_path) -> None:
    chat = COMMAND_BY_ID["chat"].available
    repo = str(tmp_path)
    assert chat(Context()) == "No task selected"
    assert chat(Context(issue(), repo)) is None
    assert chat(Context(issue(status="In Review", stage="build"), repo)) is None
    assert chat(Context(issue(), repo, chat="PRE-1")) is None
    # On a running job, c opens on its agent to steer it.
    assert chat(Context(issue(), repo, {"PRE-1": "running"})) is None
    assert "BUILDBANANAS_REPO" in (chat(Context(issue(), None)) or "")
    assert "have a chat" in (chat(Context(issue(stage="verify"), repo)) or "")
    done = Issue("PRE-1", "Task", "Done", "completed", "me", ("stage: build",), "", "u")
    assert chat(Context(done, repo)) == "PRE-1 is Done"


def test_run_is_refused_while_the_task_has_a_chat(tmp_path) -> None:
    run = COMMAND_BY_ID["run"].available
    assert "has a chat open" in (
        run(Context(issue(), str(tmp_path), chat="PRE-1")) or ""
    )
    assert run(Context(issue(), str(tmp_path), chat="PRE-2")) is None


def test_chat_window_commands_need_an_open_chat() -> None:
    for command in ("focus_chat", "close_chat"):
        available = COMMAND_BY_ID[command].available
        assert "No chat is open" in (available(Context()) or "")
        assert available(Context(chat="PRE-1")) is None
