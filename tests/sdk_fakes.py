"""A stand-in for the Agent SDK client, fed real SDK message objects."""

import asyncio
from collections.abc import AsyncIterator

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    Message,
    ResultMessage,
    ToolUseBlock,
)
from claude_agent_sdk.types import StreamEvent


class FakeClient:
    def __init__(self, options: ClaudeAgentOptions) -> None:
        self.options = options
        self.sent: list[str] = []
        self.interrupts = 0
        self.disconnected = False
        self.messages: asyncio.Queue[Message | Exception | None] = asyncio.Queue()

    async def connect(self) -> None:
        pass

    async def query(self, prompt: str) -> None:
        self.sent.append(prompt)

    async def receive_messages(self) -> AsyncIterator[Message]:
        while True:
            item = await self.messages.get()
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def disconnect(self) -> None:
        self.disconnected = True
        self.messages.put_nowait(None)

    def push(self, *messages: Message | Exception | None) -> None:
        for message in messages:
            self.messages.put_nowait(message)


def text(chunk: str) -> StreamEvent:
    event = {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": chunk},
    }
    return StreamEvent(uuid="u", session_id="s", event=event)


def tool(
    name: str,
    tool_input: dict,
    parent: str | None = None,
    usage: dict | None = None,
) -> AssistantMessage:
    block = ToolUseBlock(id="t", name=name, input=tool_input)
    return AssistantMessage(
        content=[block], model="m", parent_tool_use_id=parent, usage=usage
    )


def usage(fresh: int, cached: int, written: int) -> dict:
    return {
        "input_tokens": fresh,
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": written,
    }


def result(
    total: float | None,
    session_id: str = "chat-1",
    subtype: str = "success",
    is_error: bool = False,
    terminal_reason: str | None = "completed",
    **fields,
) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=1,
        session_id=session_id,
        total_cost_usd=total,
        terminal_reason=terminal_reason,
        **fields,
    )
