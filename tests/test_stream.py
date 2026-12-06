import json
from pathlib import Path

import pytest

from buildbananas.core.stream import Outcome, Progress

RECORDINGS = Path(__file__).parent / "fixtures" / "stream"


def replay(name: str) -> tuple[Progress, list[dict], list[str]]:
    progress = Progress()
    events, phases = [], []
    for line in (RECORDINGS / f"{name}.jsonl").read_text().splitlines():
        events.append(progress.feed(line))
        if not phases or phases[-1] != progress.phase:
            phases.append(progress.phase)
    return progress, events, phases


def test_design_run() -> None:
    progress, events, phases = replay("design")
    assert phases == ["starting", "exploring", "writing"]
    assert progress.session_id == "2f88947f-0cae-42a9-bcfb-dd02bc0d4a55"
    assert progress.tool_calls == 4
    assert progress.last_tool == "Read"
    assert progress.turns == 5
    assert (
        progress.input_tokens,
        progress.cache_read_tokens,
        progress.cache_creation_tokens,
        progress.output_tokens,
    ) == (8, 17618, 3089, 482)
    assert [e["type"] for e in events].count("rate_limit_event") == 1
    # The last request: 2 fresh + 5074 cached + 1020 newly cached tokens.
    assert progress.context_tokens == 6096
    assert [e["context_tokens"] for e in events if e["type"] == "assistant"][-1] == 6096

    outcome = progress.outcome(0)
    assert outcome.ok
    assert outcome.label == "done"
    assert outcome.cost_usd == 0.0379076
    assert outcome.text is not None
    assert outcome.text.startswith("`MAX_CONCURRENT_AGENTS = 3` is defined")


def test_build_run_moves_through_every_phase() -> None:
    progress, events, phases = replay("build")
    assert phases == ["starting", "exploring", "editing", "running", "writing"]
    assert progress.tool_calls == 3
    tools = [
        block
        for event in events
        if event["type"] == "assistant"
        for block in event["content"]
        if block["type"] == "tool_use"
    ]
    assert [t["name"] for t in tools] == ["Read", "Edit", "Bash"]
    assert tools[2]["input"] == "python -c 'import calc; print(calc.sub(5, 3))'"
    assert progress.outcome(0) == Outcome(
        ok=True,
        label="done",
        text="I added `sub(a, b)` to `calc.py`, and running `calc.sub(5, 3)` printed `2`.",
        cost_usd=0.0318112,
    )


def test_live_counters_before_the_result() -> None:
    progress = Progress()
    lines = (RECORDINGS / "design.jsonl").read_text().splitlines()
    for line in lines[:-1]:
        progress.feed(line)
    assert progress.turns == 4
    assert (progress.input_tokens, progress.cache_read_tokens) == (8, 17618)
    assert progress.output_tokens is None
    assert progress.cost_usd is None


def assistant(message_id: str, cached: int, parent: str | None = None) -> str:
    usage = {"input_tokens": 1, "cache_read_input_tokens": cached}
    body = {"id": message_id, "content": [], "usage": usage}
    return json.dumps(
        {"type": "assistant", "parent_tool_use_id": parent, "message": body}
    )


def test_context_is_the_latest_request_not_a_subagents() -> None:
    progress = Progress()
    progress.feed(assistant("m1", 120_000))
    event = progress.feed(assistant("s1", 9_000, parent="agent-call"))
    assert event["context_tokens"] is None
    assert progress.context_tokens == 120_001
    progress.feed(assistant("m2", 40_000))
    # After a compaction the context shrinks, while the spend keeps adding up.
    assert progress.context_tokens == 40_001
    assert progress.cache_read_tokens == 169_000


def test_a_fresh_session_carries_the_totals_on() -> None:
    progress = Progress()
    progress.feed(assistant("m1", 300_000))
    progress.feed(json.dumps({"type": "result", "total_cost_usd": 1.5, "num_turns": 9}))
    progress.next_round()
    assert (progress.context_tokens, progress.result) == (0, None)
    progress.feed(assistant("m2", 20_000))
    progress.feed(
        json.dumps({"type": "result", "total_cost_usd": 0.25, "num_turns": 2})
    )
    assert progress.context_tokens == 20_001
    assert (progress.cost_usd, progress.turns) == (1.75, 11)


def test_budget_reached() -> None:
    progress, _, _ = replay("budget")
    assert progress.outcome(1) == Outcome(
        ok=False, label="failed: budget reached", cost_usd=0.0218504
    )


def test_sigint_still_reports_a_result_and_cost() -> None:
    progress, events, _ = replay("sigint")
    assert events[-1]["terminal_reason"] == "aborted_streaming"
    outcome = progress.outcome(0)
    assert outcome.label == "failed: error_during_execution"
    assert outcome.cost_usd == 0.0034582000000000002
    assert (progress.cache_read_tokens, progress.cache_creation_tokens) == (9045, 783)


def test_sigterm_leaves_no_result() -> None:
    progress, _, phases = replay("sigterm")
    # Parallel tool calls: five tool_use blocks over two model responses.
    assert (progress.tool_calls, progress.turns) == (5, 2)
    assert phases[-1] == "exploring"
    assert progress.outcome(143, "  boom\n") == Outcome(
        ok=False, label="failed: exited 143", detail="boom"
    )


def test_api_retry_sets_the_phase_until_the_next_message() -> None:
    progress = Progress()
    event = progress.feed(
        json.dumps(
            {
                "type": "system",
                "subtype": "api_retry",
                "attempt": 2,
                "max_retries": 10,
                "retry_delay_ms": 4000,
                "error_status": 429,
                "error": "rate_limit",
                "uuid": "u",
                "session_id": "s",
            }
        )
    )
    assert event == {
        "type": "api_retry",
        "attempt": 2,
        "max_retries": 10,
        "error": "rate_limit",
        "error_status": 429,
    }
    assert progress.phase == "retrying (rate_limit)"
    progress.feed(
        json.dumps(
            {
                "type": "assistant",
                "message": {"id": "m", "content": [{"type": "text", "text": "hi"}]},
            }
        )
    )
    assert progress.phase == "writing"


@pytest.mark.parametrize("line", ["", "not json", "[1, 2]", '"text"'])
def test_bad_lines_are_reported_not_raised(line: str) -> None:
    progress = Progress()
    assert progress.feed(line) == {"type": "unparsed", "chars": len(line)}
    assert progress.phase == "starting"


def test_unknown_tool_keeps_the_phase() -> None:
    progress = Progress()
    progress.feed(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "m",
                    "content": [{"type": "tool_use", "name": "TodoWrite", "input": {}}],
                },
            }
        )
    )
    assert (progress.phase, progress.last_tool, progress.tool_calls) == (
        "starting",
        "TodoWrite",
        1,
    )


def result_line(**fields: object) -> str:
    return json.dumps({"type": "result", "total_cost_usd": 0.5, **fields})


@pytest.mark.parametrize(
    ("fields", "exit_code", "expected"),
    [
        (
            {"subtype": "success", "is_error": True, "result": "Not logged in"},
            1,
            Outcome(
                ok=False, label="failed: error", detail="Not logged in", cost_usd=0.5
            ),
        ),
        (
            {"subtype": "success", "is_error": False, "result": "  "},
            0,
            Outcome(ok=False, label="failed: empty result", cost_usd=0.5),
        ),
        (
            {"subtype": "error_max_turns", "errors": ["a", "b"]},
            1,
            Outcome(
                ok=False, label="failed: error_max_turns", detail="a; b", cost_usd=0.5
            ),
        ),
    ],
)
def test_result_outcomes(fields: dict, exit_code: int, expected: Outcome) -> None:
    progress = Progress()
    progress.feed(result_line(**fields))
    assert progress.outcome(exit_code) == expected


def test_no_result_with_a_clean_exit() -> None:
    assert Progress().outcome(0) == Outcome(ok=False, label="failed: no result")


def test_the_last_result_wins() -> None:
    progress = Progress()
    progress.feed(result_line(subtype="error_during_execution", errors=["x"]))
    progress.feed(result_line(subtype="success", is_error=False, result="ok"))
    assert progress.outcome(0).label == "done"
