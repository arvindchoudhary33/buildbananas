from collections.abc import Sequence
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
from buildbananas.services.console import (
    DENIED,
    ConsoleActionError,
    ConsoleTools,
    console_context,
    console_tools,
)
from buildbananas.services.guides import read_guide

COMMANDS_BY_ID = {command.id: command for command in COMMANDS}
ASK = ToolPermissionContext()


class Host:
    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.answer = True
        self.asked: list[tuple[str, str]] = []
        self.done: list[tuple[str, str | None, str | None]] = []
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

    async def perform(self, command: str, issue: Issue | None, arg: str | None) -> str:
        if self.fail:
            raise ConsoleActionError(self.fail)
        identifier = issue.identifier if issue else None
        self.done.append((command, identifier, arg))
        return f"{command} {identifier}"


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(str(tmp_path))


@pytest.fixture
def console(host: Host) -> ConsoleTools:
    return console_tools(host, COMMANDS_BY_ID, host.repo)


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
