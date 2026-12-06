"""Read `claude -p --output-format stream-json --verbose` output, one line at a time.

Pure: no I/O and no clock. The job feeds each stdout line to `Progress.feed`,
logs the condensed event it returns, and asks for the `outcome` once claude exits.
"""

import json
from dataclasses import dataclass, field
from typing import Any

PHASES = {
    "Read": "exploring",
    "Grep": "exploring",
    "Glob": "exploring",
    "Edit": "editing",
    "Write": "editing",
    "Bash": "running",
}
SUMMARY_KEYS = ("command", "file_path", "pattern", "path", "url", "description", "task")
SUMMARY_LIMIT = 120
DETAIL_LIMIT = 300
BUDGET_SUBTYPE = "error_max_budget_usd"


@dataclass(frozen=True)
class Outcome:
    ok: bool
    label: str
    text: str | None = None
    detail: str | None = None
    cost_usd: float | None = None


@dataclass
class Progress:
    session_id: str | None = None
    phase: str = "starting"
    last_tool: str | None = None
    tool_calls: int = 0
    turns: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    # What the agent's latest request sent, not counting subagents: its context now.
    context_tokens: int = 0
    output_tokens: int | None = None
    cost_usd: float | None = None
    result: dict[str, Any] | None = field(default=None, repr=False)
    _message_ids: set[str] = field(default_factory=set, repr=False)
    # What the earlier sessions of this run spent; each result reports only its own.
    _spent: tuple[float, int, int] = field(default=(0.0, 0, 0), repr=False)

    def next_round(self) -> None:
        """A fresh session continues the run: totals carry on, its context starts empty."""
        self._spent = (self.cost_usd or 0.0, self.turns, self.output_tokens or 0)
        self.result = None
        self.context_tokens = 0
        self.phase = "starting"

    def feed(self, line: str) -> dict[str, Any]:
        try:
            message = json.loads(line)
        except ValueError:
            return {"type": "unparsed", "chars": len(line)}
        if not isinstance(message, dict):
            return {"type": "unparsed", "chars": len(line)}

        kind = message.get("type")
        subtype = message.get("subtype")
        if kind == "system" and subtype == "init":
            return self._init(message)
        if kind == "system" and subtype == "api_retry":
            return self._retry(message)
        if kind == "assistant":
            return self._assistant(message)
        if kind == "user":
            return self._user(message)
        if kind == "result":
            return self._result(message)
        return {"type": kind, "subtype": subtype}

    def outcome(self, exit_code: int, stderr: str = "") -> Outcome:
        if self.result is None:
            if exit_code == 0:
                return Outcome(ok=False, label="failed: no result")
            return Outcome(
                ok=False,
                label=f"failed: exited {exit_code}",
                detail=_tail(stderr) or None,
            )

        subtype = self.result.get("subtype")
        text = (self.result.get("result") or "").strip()
        if subtype == BUDGET_SUBTYPE:
            return Outcome(
                ok=False, label="failed: budget reached", cost_usd=self.cost_usd
            )
        if subtype != "success":
            errors = "; ".join(str(e) for e in self.result.get("errors") or ())
            return Outcome(
                ok=False,
                label=f"failed: {subtype}",
                detail=_tail(errors) or None,
                cost_usd=self.cost_usd,
            )
        if self.result.get("is_error"):
            return Outcome(
                ok=False,
                label="failed: error",
                detail=_tail(text) or None,
                cost_usd=self.cost_usd,
            )
        if not text:
            return Outcome(
                ok=False, label="failed: empty result", cost_usd=self.cost_usd
            )
        return Outcome(ok=True, label="done", text=text, cost_usd=self.cost_usd)

    def _init(self, message: dict[str, Any]) -> dict[str, Any]:
        self.session_id = message.get("session_id")
        return {
            "type": "init",
            "session_id": self.session_id,
            "model": message.get("model"),
        }

    def _retry(self, message: dict[str, Any]) -> dict[str, Any]:
        error = message.get("error") or "unknown"
        self.phase = f"retrying ({error})"
        return {
            "type": "api_retry",
            "attempt": message.get("attempt"),
            "max_retries": message.get("max_retries"),
            "error": error,
            "error_status": message.get("error_status"),
        }

    def _assistant(self, message: dict[str, Any]) -> dict[str, Any]:
        body = message.get("message") or {}
        message_id = body.get("id")
        parent = message.get("parent_tool_use_id")
        # One model response arrives as several messages that share an id and
        # repeat its usage, so each id is counted once.
        if message_id and message_id not in self._message_ids:
            self._message_ids.add(message_id)
            self.turns += 1
            usage = body.get("usage") or {}
            self.input_tokens += usage.get("input_tokens") or 0
            self.cache_read_tokens += usage.get("cache_read_input_tokens") or 0
            self.cache_creation_tokens += usage.get("cache_creation_input_tokens") or 0
            if parent is None:
                self.context_tokens = context_size(usage)

        content = []
        for block in body.get("content") or ():
            block_type = block.get("type")
            if block_type == "tool_use":
                name = block.get("name")
                self.tool_calls += 1
                self.last_tool = name
                self.phase = PHASES.get(name, self.phase)
                content.append(
                    {
                        "type": "tool_use",
                        "name": name,
                        "input": tool_summary(block.get("input")),
                    }
                )
            elif block_type == "text":
                self.phase = "writing"
                text = block.get("text") or ""
                content.append({"type": "text", "chars": len(text), "text": text})
            else:
                content.append({"type": block_type})
        return {
            "type": "assistant",
            "message_id": message_id,
            "parent_tool_use_id": parent,
            "context_tokens": self.context_tokens if parent is None else None,
            "content": content,
        }

    def _user(self, message: dict[str, Any]) -> dict[str, Any]:
        # `--replay-user-messages` echoes each message sent on stdin as claude reads it.
        if message.get("isReplay"):
            return {"type": "replay", "uuid": message.get("uuid")}
        content = (message.get("message") or {}).get("content")
        blocks = content if isinstance(content, list) else ()
        results = [b for b in blocks if b.get("type") == "tool_result"]
        return {
            "type": "user",
            "parent_tool_use_id": message.get("parent_tool_use_id"),
            "tool_results": len(results),
            "tool_errors": sum(1 for b in results if b.get("is_error")),
        }

    def _result(self, message: dict[str, Any]) -> dict[str, Any]:
        self.result = message
        self.session_id = message.get("session_id") or self.session_id
        cost, turns, output = self._spent
        total = message.get("total_cost_usd")
        self.cost_usd = None if total is None else cost + total
        if message.get("num_turns"):
            self.turns = turns + message["num_turns"]
        # modelUsage also covers subagents, but after a SIGINT it can report less
        # than the stream already showed, so a total never goes down.
        models = (message.get("modelUsage") or {}).values()
        if models:
            self.input_tokens = max(
                self.input_tokens, sum(m.get("inputTokens") or 0 for m in models)
            )
            self.cache_read_tokens = max(
                self.cache_read_tokens,
                sum(m.get("cacheReadInputTokens") or 0 for m in models),
            )
            self.cache_creation_tokens = max(
                self.cache_creation_tokens,
                sum(m.get("cacheCreationInputTokens") or 0 for m in models),
            )
            self.output_tokens = output + sum(
                m.get("outputTokens") or 0 for m in models
            )
        return {
            "type": "result",
            "subtype": message.get("subtype"),
            "is_error": message.get("is_error"),
            "num_turns": message.get("num_turns"),
            "total_cost_usd": self.cost_usd,
            "duration_ms": message.get("duration_ms"),
            "terminal_reason": message.get("terminal_reason"),
            "answered": message.get("user_message_uuids"),
        }


def context_size(usage: dict[str, Any]) -> int:
    return (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
    )


def tool_summary(tool_input: Any) -> str | None:
    if not isinstance(tool_input, dict):
        return None
    for key in SUMMARY_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value[:SUMMARY_LIMIT]
    return None


def _tail(text: str) -> str:
    return text.strip()[-DETAIL_LIMIT:]
