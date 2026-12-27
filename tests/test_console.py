from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)
from conftest import SAMPLE

from buildbananas.core.commands import COMMANDS, Context
from buildbananas.core.models import Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import console as console_module
from buildbananas.services.config import read_workflow
from buildbananas.services.console import (
    DENIED,
    SETUP_REQUEST,
    ConsoleActionError,
    ConsoleTools,
    console_context,
    console_tools,
)
from buildbananas.services.guides import read_guide
from buildbananas.services.linear import LinearError, Team

COMMANDS_BY_ID = {command.id: command for command in COMMANDS}
ASK = ToolPermissionContext()


class Host:
    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.answer = True
        self.asked: list[tuple[str, str]] = []
        self.done: list[tuple[str, str | None, str | None]] = []
        self.descriptions: list[str | None] = []
        self.jobs: dict[str, str] = {}
        self.fail: str | None = None
        self.log: str | None = None

    def tasks(self) -> Sequence[Issue]:
        return SAMPLE

    def agent(self, identifier: str) -> str | None:
        return self.jobs.get(identifier)

    async def comments(self, issue: Issue) -> Sequence[Comment]:
        if self.fail:
            raise ConsoleActionError(self.fail)
        return [
            Comment("bot", "**[designer]**\n\n## Approach\nQueue.", "1"),
            Comment("arvind", "**[console]** Add retries.", "2"),
        ]

    def job_log(self, identifier: str) -> str | None:
        return self.log

    def context_for(self, issue: Issue | None) -> Context:
        return Context(issue, self.repo, self.jobs, None, None, True)

    async def ask(self, title: str, question: str) -> bool:
        self.asked.append((title, question))
        return self.answer

    async def perform(
        self,
        command: str,
        issue: Issue | None,
        arg: str | None,
        description: str | None = None,
    ) -> str:
        if self.fail:
            raise ConsoleActionError(self.fail)
        identifier = issue.identifier if issue else None
        self.done.append((command, identifier, arg))
        self.descriptions.append(description)
        return f"{command} {identifier}"


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(str(tmp_path))


@pytest.fixture
def console(host: Host) -> ConsoleTools:
    return console_tools(host, COMMANDS_BY_ID, host.repo, "key")


async def call(console: ConsoleTools, name: str, **args) -> tuple[str, bool]:
    result = await console.tools[name].handler(args)
    return result["content"][0]["text"], bool(result.get("is_error"))


async def test_reads_run_without_asking(console: ConsoleTools, host: Host) -> None:
    for name in ("list_tasks", "show_task", "show_log"):
        verdict = await console.can_use_tool(f"mcp__console__{name}", {}, ASK)
        assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == []


@pytest.mark.parametrize(
    ("name", "tool_input", "allowed"),
    [
        ("Read", {"file_path": "src/app.py"}, True),
        ("Read", {"file_path": "../secret"}, False),
        ("Read", {"file_path": "/etc/hostname"}, False),
        ("Grep", {"pattern": "x"}, True),
        ("Glob", {"pattern": "*.py", "path": "/"}, False),
        ("Bash", {"command": "ls"}, False),
        ("mcp__other__approve", {"task": "PRE-336"}, False),
    ],
)
async def test_other_tools_stay_inside_the_repo(
    console: ConsoleTools, host: Host, name: str, tool_input: dict, allowed: bool
) -> None:
    verdict = await console.can_use_tool(name, tool_input, ASK)
    assert isinstance(verdict, PermissionResultAllow) == allowed
    assert host.asked == []


async def test_a_write_asks_the_key_question(console: ConsoleTools, host: Host) -> None:
    verdict = await console.can_use_tool(
        "mcp__console__approve", {"task": "pre-336"}, ASK
    )
    assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == [
        ("Approve", "Approve PRE-336: design → build, status In Progress?")
    ]


async def test_a_no_is_a_deny_claude_reads(console: ConsoleTools, host: Host) -> None:
    host.answer = False
    verdict = await console.can_use_tool(
        "mcp__console__reject", {"task": "PRE-336", "note": "Add retries"}, ASK
    )
    assert verdict == PermissionResultDeny(message=DENIED)
    assert host.asked == [
        ("Send back with a note", 'Send PRE-336 back to design with "Add retries"?')
    ]


@pytest.mark.parametrize(
    ("name", "tool_input", "message"),
    [
        ("approve", {"task": "PRE-999"}, "No task PRE-999 on the board"),
        ("approve", {"task": "PRE-364"}, "PRE-364 is not waiting at a gate (Todo)"),
        ("reject", {"task": "PRE-336"}, "mcp__console__reject needs a note."),
        ("comment", {"task": "PRE-336", "text": "  "}, "needs a text"),
        ("stop", {"task": "PRE-336"}, "PRE-336 has no agent running"),
        ("new_task", {}, "mcp__console__new_task needs a title."),
        ("close_task", {"task": "PRE-337"}, "PRE-337 is Done"),
    ],
)
async def test_a_write_that_cannot_run_is_refused_without_asking(
    console: ConsoleTools, host: Host, name: str, tool_input: dict, message: str
) -> None:
    verdict = await console.can_use_tool(f"mcp__console__{name}", tool_input, ASK)
    assert isinstance(verdict, PermissionResultDeny)
    assert message in verdict.message
    assert host.asked == []


async def test_list_tasks(console: ConsoleTools, host: Host) -> None:
    host.jobs = {"PRE-304": "running · editing"}
    text, error = await call(console, "list_tasks")
    assert not error
    lines = text.splitlines()
    assert len(lines) == len(SAMPLE)
    assert lines[0] == (
        "PRE-336 · design · In Review · Background runner so agents survive closing the TUI"
    )
    assert (
        "PRE-304 · build · In Progress · Per-project setup flow in the TUI · agent: running · editing"
        in lines
    )


async def test_show_task(console: ConsoleTools, host: Host) -> None:
    text, error = await call(console, "show_task", task="PRE-336")
    assert not error
    assert text.startswith("# PRE-336 Background runner")
    assert "Move agent runs out of the TUI process." in text
    assert "## Latest handoff\n\n**[designer]**\n\n## Approach\nQueue." in text
    # A console comment is feedback, not a handoff.
    assert "arvind: **[console]** Add retries." in text


async def test_show_task_says_why_comments_failed(
    console: ConsoleTools, host: Host
) -> None:
    host.fail = "Linear is down"
    assert await call(console, "show_task", task="PRE-336") == ("Linear is down", True)


async def test_show_log_keeps_the_end(console: ConsoleTools, host: Host) -> None:
    assert await call(console, "show_log", task="PRE-336") == (
        "PRE-336 has no job log.",
        False,
    )
    host.log = "\n".join(f"line {n}" for n in range(100))
    text, _ = await call(console, "show_log", task="PRE-336")
    assert text.splitlines() == [f"line {n}" for n in range(40, 100)]


async def test_a_write_runs_the_command(console: ConsoleTools, host: Host) -> None:
    assert await call(console, "reject", task="PRE-336", note=" Add retries ") == (
        "reject PRE-336",
        False,
    )
    assert host.done == [("reject", "PRE-336", "Add retries")]


async def test_a_write_checks_again_before_running(
    console: ConsoleTools, host: Host
) -> None:
    host.jobs = {"PRE-336": "running"}
    text, error = await call(console, "run", task="PRE-336")
    assert error
    assert text == "PRE-336 already has an agent (running)"
    assert host.done == []


async def test_a_failed_write_is_an_error_result(
    console: ConsoleTools, host: Host
) -> None:
    host.fail = "Linear rejected the comment"
    assert await call(console, "comment", task="PRE-336", text="hi") == (
        "Linear rejected the comment",
        True,
    )


async def test_new_task_needs_no_task(console: ConsoleTools, host: Host) -> None:
    verdict = await console.can_use_tool(
        "mcp__console__new_task", {"title": "Fix it"}, ASK
    )
    assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == [("New task", 'New design task, Todo: "Fix it"?')]
    assert await call(console, "new_task", title=" Fix it ") == (
        "new_task None",
        False,
    )
    assert host.done == [("new_task", None, "Fix it")]
    assert host.descriptions == [None]


async def test_a_new_tasks_description_is_asked_about_and_kept(
    console: ConsoleTools, host: Host
) -> None:
    description = "Why it is needed.\n\nDone when the board loads fast."
    verdict = await console.can_use_tool(
        "mcp__console__new_task",
        {"title": "Fix it", "description": f" {description} "},
        ASK,
    )
    assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == [
        ("New task", f'New design task, Todo: "Fix it"?\n\n{description}')
    ]
    await call(console, "new_task", title="Fix it", description=description)
    assert host.descriptions == [description]
    schema = console.tools["new_task"].input_schema
    assert schema["required"] == ["title"]
    assert set(schema["properties"]) == {"title", "description"}


async def test_close_task_asks_and_says_it_stops_a_running_agent(
    console: ConsoleTools, host: Host
) -> None:
    verdict = await console.can_use_tool(
        "mcp__console__close_task", {"task": "PRE-364"}, ASK
    )
    assert isinstance(verdict, PermissionResultAllow)
    host.jobs = {"PRE-364": "running"}
    verdict = await console.can_use_tool(
        "mcp__console__close_task", {"task": "PRE-364"}, ASK
    )
    assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == [
        ("Close the task", "Close PRE-364? Sets Canceled."),
        (
            "Close the task",
            "Close PRE-364?\n\n1. Stop its agent and wait for it to end\n"
            "2. Set Canceled",
        ),
    ]


async def test_write_guide_asks_then_writes_the_guide(
    console: ConsoleTools, host: Host
) -> None:
    tool_input = {"role": "Verifier", "text": "# Checks\n\nuv run pytest\n"}
    verdict = await console.can_use_tool("mcp__console__write_guide", tool_input, ASK)
    assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == [
        (
            "Write a project guide",
            "Write the verifier guide to .buildbananas/verifier.md (3 lines)? "
            "It is new.",
        )
    ]
    assert await call(console, "write_guide", **tool_input) == (
        "Wrote .buildbananas/verifier.md. The verifier reads it from its next run "
        "on. The user commits it.",
        False,
    )
    assert read_guide(host.repo, "verifier") == "# Checks\n\nuv run pytest"
    await console.can_use_tool("mcp__console__write_guide", tool_input, ASK)
    assert host.asked[-1][1].endswith("It replaces the one there.")


@pytest.mark.parametrize(
    ("tool_input", "message"),
    [
        ({"role": "tester", "text": "x"}, "No such role: tester"),
        ({"role": "builder", "text": "  \n"}, "The guide is empty."),
    ],
)
async def test_write_guide_refuses_without_asking(
    console: ConsoleTools, host: Host, tool_input: dict, message: str
) -> None:
    verdict = await console.can_use_tool("mcp__console__write_guide", tool_input, ASK)
    assert isinstance(verdict, PermissionResultDeny)
    assert verdict.message.startswith(message)
    assert host.asked == []


async def test_a_guide_you_say_no_to_is_not_written(
    console: ConsoleTools, host: Host
) -> None:
    host.answer = False
    verdict = await console.can_use_tool(
        "mcp__console__write_guide", {"role": "builder", "text": "x"}, ASK
    )
    assert isinstance(verdict, PermissionResultDeny)
    assert verdict.message == DENIED
    assert read_guide(host.repo, "builder") is None


def test_the_console_knows_where_the_guides_are() -> None:
    brief = console_context("Agent Workflow Harness")
    assert ".buildbananas/<role>.md (designer, builder, verifier)" in brief
    assert "write_guide" in brief


PLATFORM = Team(
    id="team-id",
    name="Platform",
    key="PLT",
    states={"Todo": "unstarted", "In Progress": "started", "Done": "completed"},
    labels=("stage: design", "Bug"),
    projects=("Payments", "Ledger"),
    more_projects=True,
)
CONFIG = {
    "team": "Platform",
    "project": "Payments",
    "new": "Todo",
    "working": "In Progress",
    "gate": "In Review",
    "done": "Done",
    "canceled": "Canceled",
}


@pytest.fixture
def linear(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fakes Linear for the setup tools; returns the labels and projects they
    created."""
    created: list[str] = []

    async def fetch_teams(api_key: str) -> list[tuple[str, str]]:
        return [("Platform", "PLT"), ("Design", "DES")]

    async def fetch_team(api_key: str, name: str) -> Team:
        if name != "Platform":
            raise LinearError(f"Expected one Linear team named {name}, found 0")
        return replace(PLATFORM, labels=(*PLATFORM.labels, *created))

    async def check_workflow(api_key: str, chosen: Workflow) -> Team:
        if chosen.gate != "In Review":
            raise LinearError(f"Platform has no status {chosen.gate} (for gate)")
        return await fetch_team(api_key, chosen.team or "")

    async def create_stage_labels(api_key: str, team: str) -> list[str]:
        missing = (await fetch_team(api_key, team)).missing_stage_labels()
        created.extend(missing)
        return missing

    async def project_exists(api_key: str, name: str) -> bool:
        return name in (*PLATFORM.projects, *created)

    async def create_project(api_key: str, team: str, name: str) -> None:
        await fetch_team(api_key, team)
        created.append(name)

    for fake in (
        fetch_teams,
        fetch_team,
        check_workflow,
        create_stage_labels,
        project_exists,
        create_project,
    ):
        monkeypatch.setattr(console_module, fake.__name__, fake)
    return created


async def test_the_linear_reads_run_without_asking(
    console: ConsoleTools, host: Host, linear: list[str]
) -> None:
    for name in ("linear_teams", "linear_team"):
        verdict = await console.can_use_tool(f"mcp__console__{name}", {}, ASK)
        assert isinstance(verdict, PermissionResultAllow)
    assert await call(console, "linear_teams") == (
        "Platform (PLT)\nDesign (DES)",
        False,
    )
    text, error = await call(console, "linear_team", team="Platform")
    assert not error
    assert text == (
        "# Platform (PLT)\n\n"
        "Statuses, name: type, in Linear's order\n"
        "- Todo: unstarted\n- In Progress: started\n- Done: completed\n\n"
        "Stage labels: stage: design; missing: stage: build, stage: verify\n\n"
        "Projects: Payments, Ledger (and more not shown)"
    )
    assert await call(console, "linear_team", team="Nope") == (
        "Expected one Linear team named Nope, found 0",
        True,
    )
    assert host.asked == []


async def test_write_config_asks_then_writes_the_file(
    console: ConsoleTools, host: Host, linear: list[str]
) -> None:
    verdict = await console.can_use_tool("mcp__console__write_config", CONFIG, ASK)
    assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == [
        (
            "Write the project config",
            "Write .buildbananas/config.toml? Team Platform, project Payments. "
            "Statuses: new Todo, working In Progress, gate In Review, done Done, "
            "canceled Canceled. It is new. Platform has no stage: build, "
            "stage: verify label yet. Restart buildbananas to use it.",
        )
    ]

    text, error = await call(console, "write_config", **CONFIG)

    assert not error
    assert text.startswith("Wrote .buildbananas/config.toml. Restarting")
    assert read_workflow(host.repo) == Workflow(**CONFIG)
    await console.can_use_tool("mcp__console__write_config", CONFIG, ASK)
    assert "It replaces the one there." in host.asked[-1][1]


async def test_write_config_can_choose_the_pipeline(
    console: ConsoleTools, host: Host, linear: list[str]
) -> None:
    chosen = {**CONFIG, "stages": "build, verify", "gates": "verify"}
    verdict = await console.can_use_tool("mcp__console__write_config", chosen, ASK)
    assert isinstance(verdict, PermissionResultAllow)
    assert "Stages: build → verify; you approve verify." in host.asked[-1][1]

    _text, error = await call(console, "write_config", **chosen)

    assert not error
    assert read_workflow(host.repo) == Workflow(
        **CONFIG, stages=("build", "verify"), gates=("verify",)
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"stages": "build,verify"}, "Not written: write_config needs gates"),
        (
            {"stages": "verify,build", "gates": "build"},
            "Not written: Pipeline: stages must be in the order",
        ),
        (
            {"stages": "build", "gates": "design"},
            "Not written: Pipeline: gates lists design, which does not run",
        ),
    ],
)
async def test_write_config_refuses_a_broken_pipeline(
    console: ConsoleTools, host: Host, linear: list[str], change: dict, message: str
) -> None:
    verdict = await console.can_use_tool(
        "mcp__console__write_config", {**CONFIG, **change}, ASK
    )
    assert isinstance(verdict, PermissionResultDeny)
    assert message in verdict.message
    assert host.asked == []


def test_the_console_brief_names_the_projects_stages() -> None:
    brief = console_context("Payments", ("build", "verify"), ("verify",))
    assert "tasks move through build, verify" in brief
    assert "the user approving the step after verify" in brief
    assert "tasks move through design, build, verify" in console_context("Payments")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"gate": "Review"}, "Not written: Platform has no status Review (for gate)"),
        ({"team": "Nope"}, "Not written: Expected one Linear team named Nope"),
        ({"project": " ", "done": ""}, "Not written: write_config needs project, done"),
    ],
)
async def test_write_config_refuses_names_linear_does_not_have(
    console: ConsoleTools,
    host: Host,
    linear: list[str],
    change: dict,
    message: str,
) -> None:
    verdict = await console.can_use_tool(
        "mcp__console__write_config", {**CONFIG, **change}, ASK
    )
    assert isinstance(verdict, PermissionResultDeny)
    assert verdict.message.startswith(message)
    assert host.asked == []


async def test_a_config_you_say_no_to_is_not_written(
    console: ConsoleTools, host: Host, linear: list[str]
) -> None:
    host.answer = False
    verdict = await console.can_use_tool("mcp__console__write_config", CONFIG, ASK)
    assert isinstance(verdict, PermissionResultDeny)
    assert verdict.message == DENIED
    assert read_workflow(host.repo) == Workflow()


async def test_create_stage_labels_asks_for_the_missing_ones(
    console: ConsoleTools, host: Host, linear: list[str]
) -> None:
    team = {"team": "Platform"}
    verdict = await console.can_use_tool("mcp__console__create_stage_labels", team, ASK)
    assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == [
        (
            "Create stage labels",
            "Create the labels stage: build, stage: verify in the Linear team "
            "Platform?",
        )
    ]
    assert await call(console, "create_stage_labels", **team) == (
        "Created stage: build, stage: verify.",
        False,
    )

    verdict = await console.can_use_tool("mcp__console__create_stage_labels", team, ASK)
    assert isinstance(verdict, PermissionResultDeny)
    assert verdict.message == "Platform has every stage label."
    assert len(host.asked) == 1


async def test_create_project_asks_first(
    console: ConsoleTools, host: Host, linear: list[str]
) -> None:
    project = {"team": "Platform", "project": "Checkout"}
    verdict = await console.can_use_tool("mcp__console__create_project", project, ASK)
    assert isinstance(verdict, PermissionResultAllow)
    assert host.asked == [
        ("Create a project", "Create the Linear project Checkout in the team Platform?")
    ]
    assert await call(console, "create_project", **project) == (
        "Created the project Checkout in Platform.",
        False,
    )

    verdict = await console.can_use_tool("mcp__console__create_project", project, ASK)
    assert isinstance(verdict, PermissionResultDeny)
    assert verdict.message == "A project named Checkout already exists: use it."
    assert len(host.asked) == 1


async def test_a_project_you_say_no_to_is_not_created(
    console: ConsoleTools, host: Host, linear: list[str]
) -> None:
    host.answer = False
    project = {"team": "Platform", "project": "Checkout"}
    verdict = await console.can_use_tool("mcp__console__create_project", project, ASK)
    assert isinstance(verdict, PermissionResultDeny)
    assert verdict.message == DENIED
    assert linear == []


async def test_create_project_needs_a_name_and_a_real_team(
    console: ConsoleTools, host: Host, linear: list[str]
) -> None:
    for project, message in (
        ({"team": "Platform", "project": " "}, "The project needs a name."),
        (
            {"team": "Nope", "project": "Checkout"},
            "Expected one Linear team named Nope, found 0",
        ),
    ):
        verdict = await console.can_use_tool(
            "mcp__console__create_project", project, ASK
        )
        assert isinstance(verdict, PermissionResultDeny)
        assert verdict.message == message
    assert host.asked == []


def test_setup_asks_for_linear_then_the_guides() -> None:
    assert SETUP_REQUEST.startswith("Set up this project in two steps.\n1. Connect")
    assert "new (a new task" in SETUP_REQUEST
    assert "write_config" in SETUP_REQUEST
    assert "create_stage_labels" in SETUP_REQUEST
    assert '"How to run it" section' in SETUP_REQUEST
    assert "names of the environment variables" in SETUP_REQUEST
    assert "create it with create_project" in SETUP_REQUEST
    assert "\n2. Write the guides" in SETUP_REQUEST
    brief = console_context("Payments")
    assert '"Payments"' in brief
    assert ".buildbananas/config.toml sets the Linear team" in brief
