"""The chat dock on a running job: what its agent says and does, and messages to it.

The job owns the agent; this only follows its `events.jsonl` and writes to its
inbox (`state/job_files.py`), so it works the same whether or not the TUI started
the job. The agent reads a message after its current tool call.
"""

import asyncio
import contextlib
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from buildbananas.core.jobs import Job, Steer, context_text
from buildbananas.services.chat import (
    ChatError,
    ChatEvent,
    History,
    HistoryItem,
    Notice,
    OnChatEvent,
    TextChunk,
    ToolCall,
    TurnEnded,
)
from buildbananas.state.files import WriteError
from buildbananas.state.job_files import append_steer, read_events

POLL_SECONDS = 0.5
READ = "The agent read this."


def role(stage: str) -> str:
    return "builder" if stage == "build" else "designer"


class JobSteer:
    def __init__(
        self, root: Path, identifier: str, stage: str, on_event: OnChatEvent
    ) -> None:
        self.root = root
        self.identifier = identifier
        self.role = role(stage)
        self.on_event = on_event
        # The agent's turns belong to the job: there is no reply here to interrupt.
        self.busy = False
        self.ended = False
        self.total_usd = 0.0
        self.context_tokens = 0
        # This dock's messages, by id, until the job forwards them.
        self.waiting: dict[str, str] = {}
        # Messages the job passed to the agent, by id.
        self.forwarded: dict[str, str] = {}
        self.refused: set[str] = set()
        self._offset = 0
        self._after_text = False
        self._follower: asyncio.Task[None] | None = None

    @property
    def open(self) -> bool:
        return not self.ended

    @property
    def cost_usd(self) -> float:
        return self.total_usd

    async def start(self) -> None:
        events = await self._read()
        self.on_event(History(tuple(self._items(events, history=True))))
        self.on_event(
            Notice(
                f"The {self.role} reads a message after its current step. X stops it."
            )
        )
        self._follower = asyncio.create_task(self._follow())

    async def send(self, text: str) -> None:
        if self.ended:
            raise ChatError(
                f"The {self.role} has finished: close with q, then c chats about its output"
            )
        steer = Steer(str(uuid.uuid4()), text)
        try:
            await asyncio.to_thread(append_steer, self.root, self.identifier, steer)
        except WriteError as error:
            raise ChatError(str(error)) from error
        self.waiting[steer.id] = text

    async def interrupt(self) -> bool:
        return False

    async def close(self) -> None:
        follower, self._follower = self._follower, None
        if follower is not None:
            follower.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await follower

    async def finish(self, job: Job | None) -> None:
        """The job ended: show its last events, then what became of it."""
        if self.ended:
            return
        self.ended = True
        await self.close()
        for item in self._items(await self._read()):
            self.on_event(item)
        for text in self.waiting.values():
            self.on_event(Notice(self._undelivered(text)))
        self.waiting.clear()
        self.on_event(Notice(self._ending(job)))

    def _undelivered(self, text: str) -> str:
        return (
            f"Not delivered, the {self.role} had already given its final answer: {text}"
        )

    def _ending(self, job: Job | None) -> str:
        if job is not None and job.status == "done":
            return (
                f"The {self.role} finished and posted its handoff. "
                "Close with q, then c chats about it."
            )
        return f"The {self.role} stopped: {job.error if job else 'its job is gone'}."

    async def _follow(self) -> None:
        while True:
            await asyncio.sleep(POLL_SECONDS)
            for item in self._items(await self._read()):
                self.on_event(item)

    async def _read(self) -> list[dict[str, Any]]:
        events, self._offset = await asyncio.to_thread(
            read_events, self.root, self.identifier, self._offset
        )
        return events

    def _items(
        self, events: Iterable[dict[str, Any]], history: bool = False
    ) -> list[Any]:
        items: list[ChatEvent | HistoryItem] = []
        for event in events:
            kind = event.get("type")
            if kind == "assistant" and event.get("parent_tool_use_id") is None:
                self.context_tokens = event.get("context_tokens") or self.context_tokens
                items.extend(_blocks(event.get("content") or ()))
            elif kind == "steer":
                message_id, text = str(event.get("id")), str(event.get("text") or "")
                self.forwarded[message_id] = text
                # This dock showed its own messages as they were sent.
                if self.waiting.pop(message_id, None) is None:
                    items.append(text)
            elif kind == "late":
                for message_id in event.get("ids") or ():
                    if message_id in self.forwarded:
                        self.refused.add(message_id)
                        items.append(
                            Notice(self._undelivered(self.forwarded[message_id]))
                        )
            elif (
                kind == "replay"
                and event.get("uuid") in self.forwarded
                and event.get("uuid") not in self.refused
            ):
                items.append(Notice(READ))
            elif kind == "handoff":
                context = context_text(event.get("context_tokens") or 0)
                items.append(
                    Notice(
                        f"The {self.role} reached {context}, so it is writing a "
                        "handoff for a fresh session."
                    )
                )
            elif kind == "continue":
                items.append(Notice("A fresh session continues from the handoff."))
            elif kind == "result":
                total = event.get("total_cost_usd")
                if isinstance(total, float | int):
                    self.total_usd = max(self.total_usd, float(total))
                if not history:
                    items.append(TurnEnded(False, None, self.total_usd))
        return [self._paragraph(item) for item in items]

    def _paragraph(self, item: Any) -> Any:
        # Two texts in a row stream into one reply, so the second starts a paragraph.
        text = isinstance(item, TextChunk)
        if text and self._after_text:
            item = TextChunk(f"\n\n{item.text}")
        self._after_text = text
        return item


def _blocks(content: Iterable[dict[str, Any]]) -> list[TextChunk | ToolCall]:
    items: list[TextChunk | ToolCall] = []
    for block in content:
        if block.get("type") == "text" and block.get("text"):
            items.append(TextChunk(block["text"]))
        elif block.get("type") == "tool_use":
            items.append(ToolCall(str(block.get("name") or "?"), block.get("input")))
    return items
