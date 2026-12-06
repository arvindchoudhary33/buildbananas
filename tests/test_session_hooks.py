import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from buildbananas import session_hooks
from buildbananas.core.models import Comment
from buildbananas.session_hooks import (
    CLEARING,
    CONTINUATION,
    SAVED,
    TAIL_BYTES,
    context_tokens,
    start,
    stop,
)


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # Run inside herdr, the hook would /clear the pane running the tests.
    monkeypatch.delenv("HERDR_ENV", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    return tmp_path


def assistant(cached: int, sidechain: bool = False) -> dict:
    usage = {"input_tokens": 1, "cache_read_input_tokens": cached}
    return {"type": "assistant", "isSidechain": sidechain, "message": {"usage": usage}}


def transcript(folder: Path, *entries: dict, padding: int = 0) -> Path:
    path = folder / "session.jsonl"
    lines = [json.dumps(e) for e in entries]
    if padding:
        lines.append(json.dumps({"type": "user", "text": "x" * padding}))
    path.write_text("\n".join(lines) + "\n")
    return path


def ended(path: Path, session: str = "s1", **fields) -> dict:
    return {"session_id": session, "transcript_path": str(path), **fields}


def test_the_context_is_the_latest_main_request(state: Path) -> None:
    path = transcript(
        state,
        assistant(100_000),
        assistant(250_000),
        assistant(5_000, sidechain=True),
        {"type": "user"},
    )
    assert context_tokens(path) == 250_001


def test_the_context_is_found_past_a_long_tail(state: Path) -> None:
    path = transcript(state, assistant(310_000), padding=TAIL_BYTES * 2)
    assert context_tokens(path) == 310_001


def test_a_missing_transcript_reads_as_empty(state: Path) -> None:
    assert context_tokens(state / "missing.jsonl") == 0


def test_a_small_session_just_stops(state: Path) -> None:
    assert stop(ended(transcript(state, assistant(200_000))), "7") is None


def test_a_full_session_writes_a_handoff_that_the_cleared_one_gets(
    state: Path,
) -> None:
    path = transcript(state, assistant(305_000))
    asked = stop(ended(path), "7")
    assert asked and asked["decision"] == "block"
    assert "This session reached 305k context" in asked["reason"]
    assert "**[session handoff]**" in asked["reason"]

    reply = ended(path, stop_hook_active=True, last_assistant_message="done: A\n")
    assert stop(reply, "7") == {"systemMessage": SAVED}
    # Never asked again, though the context stays full until /clear.
    assert stop(ended(path), "7") is None

    assert start({"session_id": "s1", "source": "startup"}, "7") is None
    assert (
        start({"session_id": "s2", "source": "clear"}, "7") == CONTINUATION + "done: A"
    )
    assert start({"session_id": "s2", "source": "clear"}, "7") is None


def test_each_claude_process_gets_its_own_handoff(state: Path) -> None:
    path = transcript(state, assistant(305_000))
    stop(ended(path), "7")
    stop(ended(path, stop_hook_active=True, last_assistant_message="seven"), "7")
    assert start({"session_id": "s2", "source": "clear"}, "8") is None
    assert start({"session_id": "s2", "source": "clear"}, "7") == CONTINUATION + "seven"


def test_a_stopped_handoff_reply_is_not_saved(state: Path) -> None:
    path = transcript(state, assistant(305_000))
    stop(ended(path), "7")
    # The user pressed Esc, so this Stop ends their next turn instead.
    assert stop(ended(path, last_assistant_message="unrelated"), "7") is None
    assert stop(ended(path), "7") is None
    assert start({"session_id": "s2", "source": "clear"}, "7") is None


def test_work_in_flight_waits_for_a_later_stop(state: Path) -> None:
    path = transcript(state, assistant(305_000))
    assert stop(ended(path, background_tasks=[{"id": "t"}]), "7") is None
    assert stop(ended(path, session_crons=[{"id": "c"}]), "7") is None
    assert stop(ended(path), "7") is not None


def test_an_old_handoff_is_dropped(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = transcript(state, assistant(305_000))
    stop(ended(path), "7")
    stop(ended(path, stop_hook_active=True, last_assistant_message="old"), "7")
    later = time.time() + session_hooks.FRESH_SECONDS + 1
    monkeypatch.setattr(session_hooks.time, "time", lambda: later)
    assert start({"session_id": "s2", "source": "clear"}, "7") is None


def test_in_herdr_the_hook_clears_the_pane_itself(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    folder = state / "bin"
    folder.mkdir()
    herdr = folder / "herdr"
    log = state / "herdr.log"
    herdr.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    herdr.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    path = transcript(state, assistant(305_000))
    stop(ended(path), "7")
    reply = ended(path, stop_hook_active=True, last_assistant_message="handoff")
    with monkeypatch.context() as patch:
        patch.setattr(
            session_hooks.subprocess, "Popen", lambda argv, **_: calls.append(argv)
        )
        assert stop(reply, "7") == {"systemMessage": CLEARING}
    assert calls == [
        [sys.executable, "-m", "buildbananas.session_hooks", "clear", "w1:p9"]
    ]

    session_hooks.main(["clear", "w1:p9"])
    assert log.read_text().splitlines() == [
        "agent wait w1:p9 --until idle --until done --timeout 120000",
        "agent prompt w1:p9 /clear",
    ]


def run(event: str, data: dict, pid: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "buildbananas.session_hooks", event],
        input=json.dumps(data),
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "CLAUDE_PID": pid},
    )


def test_the_hooks_run_as_claude_code_calls_them(state: Path) -> None:
    path = transcript(state, assistant(305_000))
    asked = json.loads(run("stop", ended(path), "9").stdout)
    assert asked["decision"] == "block"
    reply = ended(path, stop_hook_active=True, last_assistant_message="handoff")
    assert json.loads(run("stop", reply, "9").stdout) == {"systemMessage": SAVED}
    cleared = run("start", {"session_id": "s2", "source": "clear"}, "9")
    assert cleared.stdout == CONTINUATION + "handoff\n"


def test_agents_never_see_a_session_handoff() -> None:
    assert Comment("me", "**[session handoff]** what is left", "").is_record
