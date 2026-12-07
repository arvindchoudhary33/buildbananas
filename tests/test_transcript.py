"""The Log tab's transcript of a job's run, from its `events.jsonl`."""

from datetime import datetime

from conftest import job

from buildbananas.core.transcript import code, transcript

AT = datetime(2026, 12, 7, 21, 41).timestamp()


def said(text: str) -> dict:
    return {
        "type": "assistant",
        "parent_tool_use_id": None,
        "content": [{"type": "text", "text": text}],
    }


def ran(*commands: str) -> dict:
    return {
        "type": "assistant",
        "parent_tool_use_id": None,
        "content": [
            {"type": "tool_use", "name": "Bash", "input": command}
            for command in commands
        ],
    }


def results(count: int, errors: int = 0) -> dict:
    return {
        "type": "user",
        "parent_tool_use_id": None,
        "tool_results": count,
        "tool_errors": errors,
    }


def test_a_chained_run_reads_stage_by_stage() -> None:
    done = job("PRE-1", "done", "verify")
    done.state.cost_usd = 0.17
    events = [
        {"type": "stage", "stage": "build", "at": AT},
        ran("cat README.md", "ls .github"),
        results(2, errors=1),
        said("Added the section."),
        {"type": "stage", "stage": "verify", "at": AT + 180},
        ran("uv run pytest -q"),
        results(1),
        said("No problems.\nVERDICT: pass"),
    ]
    assert transcript(events, done) == (
        "# Builder · 21:41\n\n"
        "- **Bash** `cat README.md`\n"
        "- ✗ **Bash** `ls .github`\n\n"
        "Added the section.\n\n"
        "# Verifier · 21:44\n\n"
        "- **Bash** `uv run pytest -q`\n\n"
        "No problems.\n\nVERDICT: pass\n\n"
        "**The verifier finished and posted its handoff** · $0.17"
    )


def test_your_messages_and_notices_show_in_order() -> None:
    running = job("PRE-1", "running", "build")
    events = [
        {"type": "stage", "stage": "build", "at": AT},
        {"type": "steer", "id": "a", "text": "use the helper"},
        {"type": "handoff", "context_tokens": 300_000},
        {"type": "continue"},
        {"type": "late", "ids": ["a", "b"]},
        {"type": "oversized", "limit": 1},
        {"type": "result", "subtype": "error_max_budget_usd"},
        {"type": "result", "subtype": "success"},
    ]
    assert transcript(events, running).split("\n\n")[1:] == [
        "> You: use the helper",
        "_Reached 300k context: writing a handoff for a fresh session._",
        "_A fresh session continues from the handoff._",
        "_2 messages arrived after the final answer._",
        "_A tool result was too large to read._",
        "_The turn ended: error_max_budget_usd._",
        "_The builder is working…_",
    ]


def test_a_subagent_and_an_unknown_event_are_left_out() -> None:
    running = job("PRE-1", "running", "design")
    subagent = {**said("inner"), "parent_tool_use_id": "tool-1"}
    events = [{"type": "stage", "stage": "design"}, subagent, {"type": "rate"}]
    assert transcript(events, running) == "# Designer\n\n_The designer is working…_"


def test_a_run_from_before_stage_events_is_headed_by_its_stage() -> None:
    failed = job("PRE-1", "failed", "build")
    assert transcript([said("Nothing to do.")], failed) == (
        "# Builder\n\nNothing to do.\n\n**The builder failed: boom**"
    )


def test_the_ending_says_how_the_job_stands() -> None:
    assert transcript([], job("PRE-1", "queued")).endswith(
        "_Waiting for a free agent slot…_"
    )
    assert transcript([], job("PRE-1", "stalled")).endswith(
        "_The designer has been quiet for a while…_"
    )


def test_a_command_with_backticks_stays_inline_code() -> None:
    assert code("echo `date`") == "`` echo `date` ``"
    assert code("plain") == "`plain`"
    assert code("a ``b`` c") == "```a ``b`` c```"
