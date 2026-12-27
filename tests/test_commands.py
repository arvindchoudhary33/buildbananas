import pytest

from buildbananas.core.commands import (
    COMMANDS,
    GLOBAL,
    Command,
    CommandLineError,
    Context,
    gate_steps,
    has_stage_chat,
    registry_problems,
    resolve,
    run_steps,
)
from buildbananas.core.models import Issue
from buildbananas.core.workflow import Workflow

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
    assert run(Context(issue(stage="verify"), repo, {})) is None
    assert run(Context(issue(stage="-"), repo, {})) == "PRE-1 has no stage label"
    assert run(Context(issue(status="In Review"), repo, {})) is None
    assert run(Context(issue("In Review", "build"), repo, {})) is None
    assert run(Context(issue("In Review", "verify"), repo, {})) == (
        "The verification of PRE-1 is In Review: approve it with a (Done), "
        "or send it back to build with x"
    )
    assert "approve or reject" in (run(Context(issue(status="Done"), repo, {})) or "")
    assert run(Context(issue(), repo, {}, finishing=frozenset({"PRE-1"}))) == (
        "PRE-1 is partway through its steps: wait for them to finish"
    )


@pytest.mark.parametrize("command", ["approve", "reject"])
def test_gate_availability(command: str) -> None:
    available = COMMAND_BY_ID[command].available
    assert available(Context()) == "No task selected"
    assert available(Context(issue(status="In Review"))) is None
    assert "not waiting at a gate" in (available(Context(issue())) or "")
    assert "no stage label" in (available(Context(issue("In Review", "-"))) or "")


def test_verify_at_the_gate_can_be_approved_or_sent_back() -> None:
    verify = Context(issue("In Review", "verify"))
    assert COMMAND_BY_ID["approve"].available(verify) is None
    assert COMMAND_BY_ID["reject"].available(verify) is None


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
        "forget_project",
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
            "approve",
            issue("In Review", "verify"),
            None,
            "Approve PRE-1: verify → Done?",
        ),
        (
            "reject",
            issue("In Review", "verify"),
            "fix the test",
            'Send PRE-1 back to build with "fix the test"?',
        ),
        (
            "run",
            issue(stage="verify"),
            None,
            "Run the verifier on PRE-1? Sets In Progress.",
        ),
        (
            "run",
            issue("In Review", "build"),
            None,
            "Approve the build of PRE-1 and start its verification?\n\n"
            "1. Approve: build → verify, with its worktree checked\n"
            "2. Start the verifier",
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


def test_closing_a_task_lists_what_else_it_does() -> None:
    confirm = COMMAND_BY_ID["close_task"].confirm
    assert confirm is not None
    assert confirm(Context(issue(), chat="PRE-1"), None) == (
        "Close PRE-1?\n\n1. Set Canceled\n2. Close its chat"
    )
    assert confirm(Context(issue(), jobs={"PRE-1": "running"}, chat="PRE-1"), None) == (
        "Close PRE-1?\n\n1. Stop its agent and wait for it to end\n"
        "2. Set Canceled\n3. Close its chat"
    )


def test_new_task_needs_nothing() -> None:
    assert COMMAND_BY_ID["new_task"].available(Context()) is None


def test_close_availability() -> None:
    close = COMMAND_BY_ID["close_task"].available
    assert close(Context()) == "No task selected"
    assert close(Context(issue())) is None
    assert close(Context(issue(status="In Review"))) is None
    assert close(Context(issue(), jobs={"PRE-1": "running"})) is None
    assert close(Context(issue(), finishing=frozenset({"PRE-1"}))) == (
        "PRE-1 is partway through its steps: wait for them to finish"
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
    # Any other task asks the console about it.
    assert chat(Context(issue(stage="verify"), repo)) is None
    done = Issue("PRE-1", "Task", "Done", "completed", "me", ("stage: build",), "", "u")
    assert chat(Context(done, repo)) is None
    assert has_stage_chat(issue())
    assert has_stage_chat(issue(status="In Review", stage="build"))
    assert not has_stage_chat(issue(stage="verify"))
    assert not has_stage_chat(issue(stage="-"))
    assert not has_stage_chat(done)


def step_texts(ctx: Context) -> list[str]:
    return [step.text for step in run_steps(ctx)]


def test_s_with_a_design_chat_open_finishes_it_and_starts_the_build() -> None:
    ctx = Context(issue(), chat="PRE-1")
    assert step_texts(ctx) == [
        "Write the final design",
        "Post it on Linear as the designer handoff",
        "Approve: design → build",
        "Close the chat",
        "Start the builder",
    ]
    written = Context(issue(), chat="PRE-1", final_stage="design")
    assert step_texts(written)[0] == "Post it on Linear as the designer handoff"
    confirm = COMMAND_BY_ID["run"].confirm
    assert confirm is not None
    assert confirm(ctx, None) == (
        "Finish the design of PRE-1 and start the build?\n\n"
        "1. Write the final design\n"
        "2. Post it on Linear as the designer handoff\n"
        "3. Approve: design → build\n"
        "4. Close the chat\n"
        "5. Start the builder"
    )


def test_s_with_a_build_chat_open_hands_the_build_off_to_the_verifier() -> None:
    ctx = Context(issue(stage="build"), chat="PRE-1")
    assert step_texts(ctx) == [
        "Write the final build summary",
        "Post it on Linear as the builder handoff",
        "Approve: build → verify, with its worktree checked",
        "Close the chat",
        "Start the verifier",
    ]
    confirm = COMMAND_BY_ID["run"].confirm
    assert confirm is not None
    assert confirm(ctx, None).startswith(
        "Finish the build of PRE-1 and start its verification?"
    )


def test_s_on_a_design_at_the_gate_approves_it_and_starts_the_build() -> None:
    ctx = Context(issue(status="In Review"))
    assert step_texts(ctx) == ["Approve: design → build", "Start the builder"]
    confirm = COMMAND_BY_ID["run"].confirm
    assert confirm is not None
    assert confirm(ctx, None) == (
        "Approve the design of PRE-1 and start the build?\n\n"
        "1. Approve: design → build\n2. Start the builder"
    )
    assert step_texts(Context(issue(), chat="PRE-2")) == ["Start the designer"]


def test_chat_window_commands_need_an_open_chat() -> None:
    for command in ("focus_chat", "close_chat"):
        available = COMMAND_BY_ID[command].available
        assert "No chat is open" in (available(Context()) or "")
        assert available(Context(chat="PRE-1")) is None


SKIP_DESIGN = Workflow(team="Pre", stages=("build", "verify"), gates=("verify",))
GATED_BUILD = Workflow(
    team="Pre", stages=("build", "verify"), gates=("build", "verify")
)


def test_a_pipeline_that_skips_a_stage_refuses_a_task_left_in_it(tmp_path) -> None:
    run = COMMAND_BY_ID["run"].available
    ctx = Context(issue(stage="design"), str(tmp_path), {}, workflow=SKIP_DESIGN)
    assert run(ctx) == "PRE-1 is in design, which this project does not run"
    ctx = Context(issue(stage="build"), str(tmp_path), {}, workflow=SKIP_DESIGN)
    assert run(ctx) is None


def test_a_new_task_starts_in_the_pipelines_first_stage() -> None:
    confirm = COMMAND_BY_ID["new_task"].confirm
    assert confirm(Context(workflow=SKIP_DESIGN), "Fix it") == (
        'New build task, Todo: "Fix it"?'
    )
    assert confirm(Context(), "Fix it") == 'New design task, Todo: "Fix it"?'


def test_the_steps_at_a_gate_follow_the_pipeline() -> None:
    assert gate_steps(Workflow(), "design") is not None
    assert [step.text for step in gate_steps(Workflow(), "build")] == [
        "Approve: build → verify, with its worktree checked",
        "Start the verifier",
    ]
    assert [step.text for step in gate_steps(GATED_BUILD, "build")] == [
        "Approve: build → verify, with its worktree checked",
        "Start the verifier",
    ]
    assert gate_steps(SKIP_DESIGN, "verify") is None
    assert gate_steps(Workflow(), "verify") is None


def test_approving_the_last_stage_says_done_and_an_earlier_one_says_the_next() -> None:
    confirm = COMMAND_BY_ID["approve"].confirm
    at_gate = issue("In Review", "build")
    assert confirm(Context(at_gate, workflow=GATED_BUILD), None) == (
        "Approve PRE-1: build → verify, status In Progress?"
    )
    last = issue("In Review", "verify")
    assert confirm(Context(last, workflow=GATED_BUILD), None) == (
        "Approve PRE-1: verify → Done?"
    )
