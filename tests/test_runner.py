import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from buildbananas.core.jobs import Steer
from buildbananas.core.stream import Progress
from buildbananas.services.runner import (
    CONTINUATION,
    STEER_NOTE,
    AgentError,
    run_design,
)

FAKE = Path(__file__).parent / "fixtures" / "fake_claude.py"
STEER = Steer("2b0e8f0e-6b8a-4d1e-9d0e-3f1c2a4b5c6d", "use the cache too")


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Puts the fake first on PATH; returns a setter for its mode."""
    folder = tmp_path / "bin"
    folder.mkdir()
    claude = folder / "claude"
    claude.write_text(
        f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(FAKE)!r}, run_name='__main__')\n"
    )
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")

    def use(mode: str, wait: float = 2.0) -> None:
        monkeypatch.setenv("FAKE_CLAUDE", mode)
        monkeypatch.setenv("FAKE_CLAUDE_WAIT", str(wait))

    return use


async def inbox(*steers: Steer, after: float = 0.0) -> AsyncIterator[Steer]:
    await asyncio.sleep(after)
    for steer in steers:
        yield steer
    # Like the job's inbox, it never ends on its own.
    await asyncio.Event().wait()


def recorder() -> tuple[list[dict[str, Any]], Any]:
    events: list[dict[str, Any]] = []

    def on_event(progress: Progress, event: dict[str, Any]) -> None:
        events.append(event)

    return events, on_event


def kinds(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [e for e in events if e.get("type") == kind]


async def test_a_run_with_no_messages_ends_after_its_result(
    fake_claude, tmp_path: Path
) -> None:
    fake_claude("steer", wait=0.2)
    events, on_event = recorder()
    result = await run_design(str(tmp_path), "design it", on_event, inbox())
    assert result.text == "design it"
    assert len(kinds(events, "replay")) == 1
    assert kinds(events, "steer") == []


async def test_a_message_sent_mid_turn_is_answered_in_that_turn(
    fake_claude, tmp_path: Path
) -> None:
    fake_claude("steer")
    events, on_event = recorder()
    result = await run_design(str(tmp_path), "design it", on_event, inbox(STEER))
    assert result.text == f"design it | {STEER.text}{STEER_NOTE}"
    assert kinds(events, "steer") == [
        {"type": "steer", "id": STEER.id, "text": STEER.text}
    ]
    assert [e["uuid"] for e in kinds(events, "replay")][-1] == STEER.id
    assert len(kinds(events, "result")) == 1


async def test_a_message_that_misses_the_turn_is_refused(
    fake_claude, tmp_path: Path
) -> None:
    fake_claude("slow", wait=0.5)
    events, on_event = recorder()
    result = await run_design(str(tmp_path), "design it", on_event, inbox(STEER))
    # claude had queued it, so the turn it started is stopped and the answer stays.
    assert result.text == "first"
    assert kinds(events, "late") == [{"type": "late", "ids": [STEER.id]}]
    assert [e["subtype"] for e in kinds(events, "result")] == [
        "success",
        "error_during_execution",
    ]


async def test_a_message_after_the_last_answer_is_not_sent(
    fake_claude, tmp_path: Path
) -> None:
    fake_claude("steer", wait=0.1)
    events, on_event = recorder()
    result = await run_design(
        str(tmp_path), "design it", on_event, inbox(STEER, after=1.0)
    )
    assert result.text == "design it"
    assert kinds(events, "steer") == []


@pytest.mark.parametrize("mode", ["old", "failed"])
async def test_stdin_closes_after_a_result_that_cannot_continue(
    fake_claude, tmp_path: Path, mode: str
) -> None:
    fake_claude(mode, wait=0.1)
    events, on_event = recorder()
    run = run_design(str(tmp_path), "design it", on_event, inbox(STEER, after=0.5))
    if mode == "failed":
        with pytest.raises(AgentError, match="error_max_turns"):
            await run
    else:
        assert (await run).text == "first"
    assert kinds(events, "steer") == []


async def test_a_full_context_hands_off_to_a_fresh_session(
    fake_claude, tmp_path: Path
) -> None:
    fake_claude("handoff", wait=0.5)
    events, on_event = recorder()
    result = await run_design(str(tmp_path), "design it", on_event, inbox())
    assert result.text == f"design it{CONTINUATION}handoff: half done"
    assert kinds(events, "handoff") == [{"type": "handoff", "context_tokens": 300_001}]
    assert len(kinds(events, "continue")) == 1
    # Each session reports its own $0.01; the run spent both.
    assert result.cost_usd == 0.02


async def test_a_message_the_handoff_missed_goes_to_the_fresh_session(
    fake_claude, tmp_path: Path
) -> None:
    fake_claude("handoff", wait=0.5)
    events, on_event = recorder()
    result = await run_design(str(tmp_path), "design it", on_event, inbox(STEER))
    assert result.text.endswith(f" | {STEER.text}{STEER_NOTE}")
    # Shown once, and not refused: the fresh session answered it.
    assert len(kinds(events, "steer")) == 1
    assert kinds(events, "late") == []
