"""The chat in the workspace, shown instead of the task: transcript, header and message box.

Everything that changes the transcript goes through this widget's message queue,
so text, tool lines and the user's messages land in the order they happened.
"""

from typing import Literal

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Markdown, Static
from textual.widgets.markdown import MarkdownStream

from buildbananas.core.jobs import context_text
from buildbananas.core.models import Issue
from buildbananas.services.chat import (
    STOPPED,
    ChatClosed,
    ChatEvent,
    DockSession,
    History,
    Notice,
    TextChunk,
    ToolCall,
    TurnEnded,
)
from buildbananas.ui.widgets.chat_input import ChatInput

State = Literal["closed", "opening", "open", "failed", "ended"]


class ChatDock(Vertical):
    ALLOW_MAXIMIZE = True
    DEFAULT_CSS = """
    ChatDock > #chat-log { height: 1fr; padding: 0 1; }
    ChatDock > #chat-log > Markdown { margin: 0; padding: 0; }
    ChatDock > #chat-log > .chat--user {
        margin: 1 0;
        padding: 0 1;
        border-left: outer $accent;
        color: $foreground;
    }
    ChatDock > #chat-log > .chat--tool { color: $text-muted; }
    ChatDock > #chat-log > .chat--notice { color: $text-muted; text-style: italic; margin-bottom: 1; }
    ChatDock > #chat-log > .chat--error { color: $error; margin-bottom: 1; }
    ChatDock > #chat-log { border-bottom: hkey $border-blurred; }
    ChatDock:focus-within > #chat-log { border-bottom: hkey $border; }
    ChatDock > ChatInput { padding: 0 1; }
    """

    class Update(Message):
        bubble = False

        def __init__(self, generation: int, item: ChatEvent | str | None) -> None:
            super().__init__()
            self.generation = generation
            # A string is the user's message; None clears the transcript.
            self.item = item

    class Finalized(Message):
        """The turn that asked for the final ended, with its reply still to check.

        The reply is None when the turn stopped, failed or a message cut it short.
        """

        def __init__(self, generation: int, reply: str | None) -> None:
            super().__init__()
            self.generation = generation
            self.reply = reply

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.identifier: str | None = None
        self.stage = ""
        # The console: a chat across all tasks, with no task of its own.
        self.console = False
        # Messages go to the agent of the task's running job, not to a chat.
        self.steering = False
        self.state: State = "closed"
        self.session: DockSession | None = None
        # Bumped on every open and close, so events from a chat that was replaced are dropped.
        self.generation = 0
        self.cost_usd = 0.0
        self.stopping = False
        self.last_reply = ""
        # The running turn was asked for by Ctrl-s.
        self.finalizing = False
        # The checked final reply, ready to post until anything else is sent.
        self.final: str | None = None
        self._reply: list[str] = []
        self._stream: MarkdownStream | None = None

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="chat-log", can_focus=False)
        yield ChatInput(id="chat-input")

    @property
    def log(self) -> VerticalScroll:
        return self.query_one("#chat-log", VerticalScroll)

    @property
    def input(self) -> ChatInput:
        return self.query_one(ChatInput)

    @property
    def busy(self) -> bool:
        return self.session is not None and self.session.busy

    @property
    def is_open(self) -> bool:
        return self.state != "closed"

    @property
    def name(self) -> str:
        return "the console" if self.console else f"the chat on {self.identifier}"

    def show(self, issue: Issue | None, steering: bool = False) -> int:
        """Open the dock on `issue`, or the console for None.

        Returns the generation its session must use.
        """
        self.generation += 1
        self.identifier = issue.identifier if issue else None
        self.stage = issue.stage if issue else ""
        self.console = issue is None
        self.steering = steering
        self.state = "opening"
        self.session = None
        self.cost_usd = 0.0
        self.stopping = False
        self.last_reply = ""
        self.finalizing = False
        self.final = None
        self._reply = []
        self.input.clear()
        self.post_message(self.Update(self.generation, None))
        self.log.anchor()
        self.refresh_header()
        return self.generation

    def hide(self) -> DockSession | None:
        """Close the dock; returns the session for the caller to close."""
        session = self.session
        self.generation += 1
        self.identifier = None
        self.console = False
        self.steering = False
        self.state = "closed"
        self.session = None
        return session

    def attach(self, generation: int, session: DockSession) -> bool:
        if generation != self.generation:
            return False
        self.session = session
        self.state = "open"
        self.cost_usd = session.cost_usd
        self.refresh_header()
        return True

    def failed(self, generation: int, error: str) -> None:
        if generation == self.generation:
            self.state = "failed"
            self.post_message(
                self.Update(generation, Notice(f"Could not open: {error}"))
            )
            self.refresh_header()

    def deliver(self, generation: int, event: ChatEvent) -> None:
        """The session's `on_event`; called from its reader task."""
        self.post_message(self.Update(generation, event))

    def said(self, text: str) -> None:
        # Anything sent changes what the chat would finalize.
        self.final_ended(None)
        self.final = None
        self.post_message(self.Update(self.generation, text))

    def asked_for_final(self) -> None:
        self.finalizing = True
        self.final = None
        what = "summary" if self.stage == "build" else self.stage
        self.note(f"Asking for the final {what}…")

    def note(self, text: str) -> None:
        self.post_message(self.Update(self.generation, Notice(text)))

    def stop_requested(self) -> None:
        self.stopping = True
        self.refresh_header()

    def problem(self) -> str | None:
        """Why a message cannot be sent now."""
        if self.state == "opening":
            return "The chat is still opening"
        if self.state == "failed":
            return "The chat did not open: close it with q and press c to try again"
        if self.steering and self.session is not None and not self.session.open:
            return f"The {self.role} has finished: close with q, then c chats about its output"
        if self.state == "ended" or self.session is None or not self.session.open:
            return "The chat has ended: close it with q and press c to reopen it"
        return None

    async def on_chat_dock_update(self, message: Update) -> None:
        if message.generation != self.generation:
            return
        item = message.item
        log = self.log
        if item is None:
            await self.end_stream()
            await log.remove_children()
        elif isinstance(item, History):
            await log.mount_all(self.history_lines(item))
        elif isinstance(item, str):
            await self.end_stream()
            await log.mount(user_line(item))
        elif isinstance(item, TextChunk):
            if self._stream is None:
                markdown = Markdown()
                await log.mount(markdown)
                self._stream = Markdown.get_stream(markdown)
            self._reply.append(item.text)
            await self._stream.write(item.text)
        elif isinstance(item, ToolCall):
            await self.end_stream()
            if self._reply:
                self._reply.append("\n\n")
            await log.mount(tool_line(item))
        elif isinstance(item, TurnEnded):
            await self.end_stream()
            self.turn_ended(item)
            if item.stopped:
                await log.mount(notice_line(STOPPED))
            elif item.error:
                await log.mount(
                    Static(Text(f"Error: {item.error}"), classes="chat--error")
                )
        elif isinstance(item, Notice):
            await self.end_stream()
            await log.mount(notice_line(item.text))
        elif isinstance(item, ChatClosed):
            await self.end_stream()
            self.final_ended(None)
            self.state = "ended"
            self.stopping = False
            await log.mount(
                Static(
                    Text(
                        f"The chat ended: {item.error}. Close it with q and press c to reopen it."
                    ),
                    classes="chat--error",
                )
            )
        self.refresh_header()

    def history_lines(self, history: History) -> list[Widget]:
        lines: list[Widget] = []
        reply: list[str] = []
        for item in history.items:
            if isinstance(item, str):
                lines.append(user_line(item))
                reply = []
            elif isinstance(item, TextChunk):
                lines.append(Markdown(item.text))
                reply.append(item.text)
            elif isinstance(item, ToolCall):
                lines.append(tool_line(item))
            else:
                lines.append(notice_line(item.text))
        if reply:
            self.last_reply = "\n\n".join(reply).strip()
        return lines

    def turn_ended(self, event: TurnEnded) -> None:
        self.stopping = False
        self.cost_usd = event.cost_usd
        reply = "".join(self._reply).strip()
        if reply:
            self.last_reply = reply
        self._reply = []
        ok = reply and not event.stopped and not event.error
        self.final_ended(reply if ok else None)

    def final_ended(self, reply: str | None) -> None:
        if self.finalizing:
            self.finalizing = False
            self.post_message(self.Finalized(self.generation, reply))

    async def end_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            await stream.stop()

    @property
    def role(self) -> str:
        return "builder" if self.stage == "build" else "designer"

    def refresh_header(self) -> None:
        if self.console:
            self.border_title = "Console · all tasks"
        elif self.steering:
            self.border_title = f"Steer · {self.identifier} · {self.role} running"
        else:
            self.border_title = f"Chat · {self.identifier} · {self.stage}"
        parts = [self.status()]
        context = self.session.context_tokens if self.session else 0
        if context:
            parts.append(context_text(context))
        # A job reports what it spent only when a turn ends.
        if self.cost_usd or not self.steering:
            parts.append(f"${self.cost_usd:.2f}")
        self.border_subtitle = " · ".join(parts)

    def status(self) -> str:
        if self.steering and self.state == "open":
            working = self.session is not None and self.session.open
            return "working" if working else "finished"
        if self.state != "open":
            return self.state
        if self.stopping:
            return "stopping"
        return "answering" if self.busy else "ready"


def user_line(text: str) -> Static:
    return Static(Text(text), classes="chat--user")


def tool_line(call: ToolCall) -> Static:
    line = f"{call.name} {call.summary}" if call.summary else call.name
    return Static(Text(line, no_wrap=True, overflow="ellipsis"), classes="chat--tool")


def notice_line(text: str) -> Static:
    return Static(Text(text), classes="chat--notice")
