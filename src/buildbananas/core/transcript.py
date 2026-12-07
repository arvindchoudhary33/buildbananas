"""A job's run as markdown for the Log tab: what each agent said and did, your
messages, and how the job ended. Built from `events.jsonl`, so it reads the same
while the job runs and after it ends.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from buildbananas.core.jobs import Job, context_text
from buildbananas.core.models import role_of

TOOL = "tool"
TEXT = "text"
# The lines the stage briefs end replies with; Markdown would join them into one.
TRAILER = re.compile(r"\n(?=(?:CHECKS|COMMIT|VERDICT):)")


@dataclass
class Block:
    kind: str
    text: str
    # A tool call whose result came back as an error.
    failed: bool = False


def transcript(events: Iterable[dict[str, Any]], job: Job) -> str:
    blocks: list[Block] = []
    # Tool calls still waiting for their results, oldest first.
    waiting: list[Block] = []
    staged = False
    for event in events:
        kind = event.get("type")
        if kind == "stage":
            staged = True
            stage = str(event.get("stage") or "")
            blocks.append(Block(TEXT, f"# {heading(stage, event.get('at'))}"))
        elif kind == "assistant" and event.get("parent_tool_use_id") is None:
            for block in event.get("content") or ():
                if block.get("type") == "text" and block.get("text"):
                    text = str(block["text"]).strip()
                    blocks.append(Block(TEXT, TRAILER.sub("\n\n", text)))
                elif block.get("type") == "tool_use":
                    call = Block(TOOL, tool_line(block))
                    blocks.append(call)
                    waiting.append(call)
        elif kind == "user" and event.get("parent_tool_use_id") is None:
            answered = int(event.get("tool_results") or 0)
            errors = int(event.get("tool_errors") or 0)
            done, waiting = waiting[:answered], waiting[answered:]
            # The result says how many failed, not which: mark the latest ones.
            for call in done[len(done) - errors :] if errors else ():
                call.failed = True
        elif kind == "steer":
            # Not bold: Textual's Markdown drops the space after a bold label.
            blocks.append(Block(TEXT, f"> You: {event.get('text') or ''}"))
        elif kind == "late":
            count = len(event.get("ids") or ())
            noun = "message" if count == 1 else "messages"
            blocks.append(
                Block(TEXT, f"_{count} {noun} arrived after the final answer._")
            )
        elif kind == "handoff":
            context = context_text(int(event.get("context_tokens") or 0))
            blocks.append(
                Block(
                    TEXT, f"_Reached {context}: writing a handoff for a fresh session._"
                )
            )
        elif kind == "continue":
            blocks.append(Block(TEXT, "_A fresh session continues from the handoff._"))
        elif kind == "oversized":
            blocks.append(Block(TEXT, "_A tool result was too large to read._"))
        elif kind == "result" and event.get("subtype") not in (None, "success"):
            blocks.append(Block(TEXT, f"_The turn ended: {event['subtype']}._"))
    # Jobs from before stage events ran one stage, the one their state names.
    if not staged:
        blocks.insert(0, Block(TEXT, f"# {heading(job.state.stage, None)}"))
    blocks.append(Block(TEXT, ending(job)))
    return render(blocks)


def heading(stage: str, at: Any) -> str:
    role = role_of(stage).capitalize()
    if isinstance(at, float | int):
        return f"{role} · {datetime.fromtimestamp(at).strftime('%H:%M')}"
    return role


def tool_line(block: dict[str, Any]) -> str:
    name = str(block.get("name") or "?")
    summary = " ".join(str(block.get("input") or "").split())
    return f"**{name}** {code(summary)}" if summary else f"**{name}**"


def code(text: str) -> str:
    """`text` as inline code, even when it holds backticks."""
    fence = "`"
    while fence in text:
        fence += "`"
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def ending(job: Job) -> str:
    state = job.state
    cost = f" · ${state.cost_usd:.2f}" if state.cost_usd is not None else ""
    role = role_of(state.stage)
    if job.status == "done":
        return f"**The {role} finished and posted its handoff**{cost}"
    if job.status == "failed":
        return f"**The {role} failed: {job.error}**{cost}"
    if job.status == "queued":
        return "_Waiting for a free agent slot…_"
    if job.status == "stalled":
        return f"_The {role} has been quiet for a while…_{cost}"
    return f"_The {role} is working…_{cost}"


def render(blocks: list[Block]) -> str:
    """Paragraphs apart; tool calls in a row make one list."""
    parts: list[str] = []
    for previous, block in zip([None, *blocks], blocks, strict=False):
        line = f"- {'✗ ' if block.failed else ''}{block.text}"
        if block.kind == TOOL and previous is not None and previous.kind == TOOL:
            parts[-1] += f"\n{line}"
        else:
            parts.append(line if block.kind == TOOL else block.text)
    return "\n\n".join(parts)
