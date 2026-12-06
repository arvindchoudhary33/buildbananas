"""`python -m buildbananas.hooks <event> [<ID> <who>]`: the agents' compaction hooks.

Claude Code runs them from the `--settings` that `compaction_settings` builds.
PreCompact tells the summary what to keep, and PostCompact posts the summary on
the task, so the work survives on Linear when the 300k handoff did not happen.
"""

import asyncio
import json
import os
import re
import shlex
import sys

from buildbananas.core.models import COMPACTION_TAG
from buildbananas.services.linear import (
    LinearError,
    add_comment,
    close_client,
    fetch_issue,
)

SUMMARY_NOTE = """This buildbananas session goes on from this summary. Keep in it: the task IDs it works on, what was done, the decisions made and why, the files changed, what was checked, what is left, and any messages from the user still to act on."""
# Two Linear calls, each allowed `linear`'s 30-second timeout.
HOOK_TIMEOUT_SECONDS = 90
# The summary arrives as <analysis>…</analysis><summary>…</summary>.
SUMMARY = re.compile(r"<summary>(.*)</summary>", re.DOTALL)


def compaction_settings(identifier: str | None = None, who: str = "") -> str:
    """The `--settings` JSON with the hooks; a session with no task posts nothing."""
    command = [sys.executable, "-m", "buildbananas.hooks"]
    hooks = {"PreCompact": [_hook([*command, "pre-compact"])]}
    if identifier:
        hooks["PostCompact"] = [_hook([*command, "post-compact", identifier, who])]
    return json.dumps({"hooks": hooks})


def _hook(argv: list[str]) -> dict:
    command = {
        "type": "command",
        "command": shlex.join(argv),
        "timeout": HOOK_TIMEOUT_SECONDS,
    }
    return {"hooks": [command]}


def summary_comment(who: str, summary: str) -> str | None:
    match = SUMMARY.search(summary)
    text = (match.group(1) if match else summary).strip()
    if not text:
        return None
    return f"{COMPACTION_TAG} The {who}'s context was compacted. Its summary:\n\n{text}"


async def post_summary(api_key: str, identifier: str, body: str) -> None:
    try:
        await add_comment(api_key, await fetch_issue(api_key, identifier), body)
    finally:
        await close_client()


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args == ["pre-compact"]:
        print(SUMMARY_NOTE)
        return
    if len(args) != 3 or args[0] != "post-compact":
        sys.exit(
            "usage: python -m buildbananas.hooks pre-compact | post-compact <ID> <who>"
        )
    _, identifier, who = args
    body = summary_comment(who, json.load(sys.stdin).get("compact_summary") or "")
    if not body:
        return
    api_key = os.environ.get("LINEAR_API_KEY")
    if not api_key:
        sys.exit(f"LINEAR_API_KEY is not set, so the summary is not on {identifier}")
    try:
        asyncio.run(post_summary(api_key, identifier, body))
    except LinearError as error:
        sys.exit(f"Could not post the summary on {identifier}: {error}")


if __name__ == "__main__":
    main()
