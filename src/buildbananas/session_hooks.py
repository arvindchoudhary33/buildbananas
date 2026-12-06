"""`python -m buildbananas.session_hooks stop|start`: handoffs in your own sessions.

Hooks in `~/.claude/settings.json` run it. Past `HANDOFF_TOKENS`, Stop keeps
Claude going for one more reply: the handoff. The next Stop saves that reply, and
after `/clear` SessionStart gives it to the fresh session. `/clear` keeps the
Claude Code process, so the saved handoff is keyed by `CLAUDE_PID`.

In a herdr pane, `clear <pane>` runs in the background and sends the `/clear`
itself once the session is idle.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from buildbananas.core.jobs import HANDOFF_TOKENS, context_text
from buildbananas.core.models import SESSION_HANDOFF_TAG
from buildbananas.state.files import WriteError, read_json, write_json
from buildbananas.state.job_files import default_root

VERSION = 1
# A handoff older than this is from another day's work, or another process
# that happens to have the same PID.
FRESH_SECONDS = 12 * 60 * 60
TAIL_BYTES = 1024 * 1024
HANDOFF_REQUEST = """This session reached {context}, so it ends here and a fresh session continues after the user runs /clear. Reply only with a handoff for it: what the task is, what you did, the decisions you made and why, the files you changed, what you checked, what is left, and any messages from the user still to act on.
If the work belongs to a Linear issue, first post the same handoff there as a comment that starts with {tag}."""
SAVED = "Handoff saved. Run /clear to continue in a fresh session."
CLEARING = "Handoff saved. Clearing to continue in a fresh session."
# Long enough for the turn to end; a session that needs the user instead
# (an approval, a question) is left alone.
CLEAR_WAIT_MS = "120000"
CONTINUATION = "# This session continues from the previous one, which ran out of context. Its handoff\n\n"


def folder() -> Path:
    return default_root() / "session-handoffs"


def context_tokens(transcript: Path) -> int:
    """The latest main-session request's prompt size, from the end of the transcript."""
    try:
        with transcript.open("rb") as file:
            size = file.seek(0, os.SEEK_END)
            tail = TAIL_BYTES
            while True:
                file.seek(max(0, size - tail))
                lines = file.read().splitlines()
                # The first line is cut unless the read started at the top.
                for line in reversed(lines if tail >= size else lines[1:]):
                    tokens = _usage_tokens(line)
                    if tokens:
                        return tokens
                if tail >= size:
                    return 0
                tail *= 4
    except OSError:
        return 0


def _usage_tokens(line: bytes) -> int:
    try:
        entry = json.loads(line)
    except ValueError:
        return 0
    if entry.get("type") != "assistant" or entry.get("isSidechain"):
        return 0
    usage = (entry.get("message") or {}).get("usage") or {}
    return sum(
        usage.get(key) or 0
        for key in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
    )


def stop(event: dict, pid: str) -> dict | None:
    path = folder() / f"{pid}.json"
    state = read_json(path, VERSION)
    session = event.get("session_id")
    if state.get("session") == session:
        if state.get("handoff") is not None:
            return None
        # Either way this session is never asked again: without the stop hook
        # active, the user stopped the handoff reply and this is a new turn.
        text = (event.get("last_assistant_message") or "").strip()
        if not event.get("stop_hook_active"):
            text = ""
        _save(path, {**state, "handoff": text, "at": time.time()})
        if not text:
            return None
        return {"systemMessage": CLEARING if _clear_later() else SAVED}
    # Work still in flight would end with /clear, so a later Stop asks instead.
    if event.get("background_tasks") or event.get("session_crons"):
        return None
    tokens = context_tokens(Path(event.get("transcript_path") or ""))
    if tokens < HANDOFF_TOKENS:
        return None
    _save(path, {"session": session, "handoff": None})
    request = HANDOFF_REQUEST.format(
        context=context_text(tokens), tag=SESSION_HANDOFF_TAG
    )
    return {"decision": "block", "reason": request}


def _save(path: Path, state: dict) -> None:
    try:
        write_json(folder(), path, VERSION, state)
    except WriteError as error:
        sys.exit(str(error))


def _clear_later() -> bool:
    pane = os.environ.get("HERDR_PANE_ID")
    if os.environ.get("HERDR_ENV") != "1" or not pane or not shutil.which("herdr"):
        return False
    # Detached with no pipes to Claude Code, so the hook returns at once.
    subprocess.Popen(
        [sys.executable, "-m", "buildbananas.session_hooks", "clear", pane],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True


def clear(pane: str) -> None:
    idle = ["--until", "idle", "--until", "done", "--timeout", CLEAR_WAIT_MS]
    waited = subprocess.run(["herdr", "agent", "wait", pane, *idle], check=False)
    if waited.returncode == 0:
        subprocess.run(["herdr", "agent", "prompt", pane, "/clear"], check=False)


def start(event: dict, pid: str) -> str | None:
    if event.get("source") != "clear":
        return None
    path = folder() / f"{pid}.json"
    state = read_json(path, VERSION)
    handoff = state.get("handoff")
    if not handoff or state.get("session") == event.get("session_id"):
        return None
    path.unlink(missing_ok=True)
    if time.time() - (state.get("at") or 0) > FRESH_SECONDS:
        return None
    return CONTINUATION + handoff


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 2 and args[0] == "clear":
        clear(args[1])
        return
    if args not in (["stop"], ["start"]):
        sys.exit("usage: python -m buildbananas.session_hooks stop|start|clear <pane>")
    pid = os.environ.get("CLAUDE_PID")
    if not pid:
        return
    event = json.load(sys.stdin)
    if args == ["stop"]:
        output = stop(event, pid)
        if output:
            print(json.dumps(output))
    else:
        context = start(event, pid)
        if context:
            print(context)


if __name__ == "__main__":
    main()
