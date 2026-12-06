"""Stands in for `claude -p --input-format stream-json`, as the live probes saw it.

A message read during the turn is echoed and answered in the same result; one
that arrives after a result starts a new turn. It ends when stdin closes, and
SIGINT ends the running turn with an interrupted result. `FAKE_CLAUDE` picks how
the first turn goes. In `handoff` the context fills up at once, and the session
that continues from the handoff runs as `steer`.
"""

import json
import os
import select
import signal
import sys
import time

FULL = {"input_tokens": 1, "cache_read_input_tokens": 300_000}
WAIT_SECONDS = float(os.environ.get("FAKE_CLAUDE_WAIT", "2"))
# The runner should have closed stdin long before this.
GIVE_UP_SECONDS = 5


def emit(message: dict) -> None:
    print(json.dumps(message), flush=True)


# Raw reads: a buffered readline would hide a waiting line from select.
pending = b""


def read(timeout: float) -> dict | str | None:
    global pending
    deadline = time.monotonic() + timeout
    while b"\n" not in pending:
        ready, _, _ = select.select([0], [], [], max(0.0, deadline - time.monotonic()))
        if not ready:
            return "timeout"
        chunk = os.read(0, 65536)
        if not chunk:
            return None
        pending += chunk
    line, _, pending = pending.partition(b"\n")
    return json.loads(line)


def replay(message: dict) -> None:
    emit({"type": "user", "isReplay": True, **message})


def result(answered: list[dict], text: str, **fields) -> None:
    message = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "total_cost_usd": 0.01,
        "session_id": "fake",
        "user_message_uuids": [m["uuid"] for m in answered],
        **fields,
    }
    emit({k: v for k, v in message.items() if v is not None})


def content(message: dict) -> str:
    return message["message"]["content"]


def interrupted(*_) -> None:
    result([], "", subtype="error_during_execution", is_error=True)
    sys.exit(0)


def main() -> None:
    signal.signal(signal.SIGINT, interrupted)
    assert {"--input-format", "--replay-user-messages", "--settings"} <= set(sys.argv)
    assert os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "383000"
    mode = os.environ.get("FAKE_CLAUDE", "steer")
    emit({"type": "system", "subtype": "init", "session_id": "fake", "model": "fake"})
    first = read(GIVE_UP_SECONDS)
    assert isinstance(first, dict)
    replay(first)
    if mode == "handoff" and "Continue from its handoff" in content(first):
        mode = "steer"
    emit(
        {
            "type": "assistant",
            "message": {
                "id": "m1",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "sleep 1"},
                    }
                ],
                **({"usage": FULL} if mode == "handoff" else {}),
            },
        }
    )
    if mode == "handoff":
        # Reads until the request for a handoff; messages before it go unanswered.
        while True:
            message = read(WAIT_SECONDS)
            assert isinstance(message, dict)
            replay(message)
            if content(message).startswith("Your context is nearly full"):
                break
        result([first, message], "handoff: half done")
    elif mode == "steer":
        # A message that arrives during the tool call is read in this turn.
        answered = [first]
        steer = read(WAIT_SECONDS)
        if isinstance(steer, dict):
            replay(steer)
            answered.append(steer)
        result(answered, " | ".join(content(m) for m in answered))
    elif mode == "slow":
        # Busy until the turn ends, so a message sent meanwhile waits for a new turn.
        time.sleep(WAIT_SECONDS)
        result([first], "first")
    elif mode == "old":
        result([first], "first", user_message_uuids=None)
    elif mode == "failed":
        result([first], "", subtype="error_max_turns", is_error=True)
    while True:
        message = read(GIVE_UP_SECONDS)
        if message is None:
            return
        if message == "timeout":
            # A failed last result, so the run fails instead of passing slowly.
            result([], "", subtype="stdin was never closed", is_error=True)
            return
        # Like claude, a new turn starts with init.
        emit(
            {"type": "system", "subtype": "init", "session_id": "fake", "model": "fake"}
        )
        replay(message)
        time.sleep(WAIT_SECONDS)
        result([message], f"next: {content(message)}")


main()
