"""The chat in the workspace, shown instead of the task: transcript, header and message box.

It renders the open chat that `ChatService` holds, so the chat outlives it.
"""

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Markdown, Static
from textual.widgets.markdown import MarkdownStream

from buildbananas.core.jobs import context_text
from buildbananas.services.chat import (
    STOPPED,
    ChatClosed,
    ChatEvent,
    History,
    Notice,
    TextChunk,
    ToolCall,
    TurnEnded,
)
from buildbananas.services.chat_service import (
    Changed,
    ChatService,
    Cleared,
    Line,
    Said,
)
from buildbananas.ui.widgets.chat_input import ChatInput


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

        def __init__(self, generation: int, line: Line) -> None:
            super().__init__()
            self.generation = generation
            self.line = line

    def __init__(self, chat: ChatService, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.chat = chat
        self._stream: MarkdownStream | None = None

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="chat-log", can_focus=False)
        yield ChatInput(id="chat-input")

    def on_mount(self) -> None:
        self._unsubscribe = self.chat.subscribe(self.heard)

    def on_unmount(self) -> None:
        self._unsubscribe()

    @property
    def log(self) -> VerticalScroll:
        return self.query_one("#chat-log", VerticalScroll)

    @property
    def input(self) -> ChatInput:
        return self.query_one(ChatInput)

    def heard(self, generation: int, line: Line) -> None:
        """Lines join this widget's message queue, so they show in the order they
        happened."""
        if isinstance(line, Cleared):
            self.input.clear()
            self.log.anchor()
        if isinstance(line, ChatEvent | Cleared | Said | Changed):
            self.post_message(self.Update(generation, line))

    async def on_chat_dock_update(self, message: Update) -> None:
        if message.generation != self.chat.generation:
            return
        line = message.line
        log = self.log
        if isinstance(line, Cleared):
            await self.end_stream()
            await log.remove_children()
        elif isinstance(line, History):
            await log.mount_all(history_lines(line))
        elif isinstance(line, Said):
            await self.end_stream()
            await log.mount(user_line(line.text))
        elif isinstance(line, TextChunk):
            if self._stream is None:
                markdown = Markdown()
                await log.mount(markdown)
                self._stream = Markdown.get_stream(markdown)
            await self._stream.write(line.text)
        elif isinstance(line, ToolCall):
            await self.end_stream()
            await log.mount(tool_line(line))
        elif isinstance(line, TurnEnded):
            await self.end_stream()
            if line.stopped:
                await log.mount(notice_line(STOPPED))
            elif line.error:
                await log.mount(
                    Static(Text(f"Error: {line.error}"), classes="chat--error")
                )
        elif isinstance(line, Notice):
            await self.end_stream()
            await log.mount(notice_line(line.text))
        elif isinstance(line, ChatClosed):
            await self.end_stream()
            await log.mount(
                Static(
                    Text(
                        f"The chat ended: {line.error}. Close it with q and press c to reopen it."
                    ),
                    classes="chat--error",
                )
            )
        self.refresh_header()

    async def end_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            await stream.stop()

    def refresh_header(self) -> None:
        chat = self.chat
        if chat.console:
            self.border_title = "Console · all tasks"
        elif chat.steering:
            self.border_title = f"Steer · {chat.identifier} · {chat.role} running"
        else:
            self.border_title = f"Chat · {chat.identifier} · {chat.stage}"
        parts = [chat.status()]
        context = chat.session.context_tokens if chat.session else 0
        if context:
            parts.append(context_text(context))
        # A job reports what it spent only when a turn ends.
        if chat.cost_usd or not chat.steering:
            parts.append(f"${chat.cost_usd:.2f}")
        self.border_subtitle = " · ".join(parts)


def history_lines(history: History) -> list[Widget]:
    lines: list[Widget] = []
    for item in history.items:
        if isinstance(item, str):
            lines.append(user_line(item))
        elif isinstance(item, TextChunk):
            lines.append(Markdown(item.text))
        elif isinstance(item, ToolCall):
            lines.append(tool_line(item))
        else:
            lines.append(notice_line(item.text))
    return lines


def user_line(text: str) -> Static:
    return Static(Text(text), classes="chat--user")


def tool_line(call: ToolCall) -> Static:
    line = f"{call.name} {call.summary}" if call.summary else call.name
    return Static(Text(line, no_wrap=True, overflow="ellipsis"), classes="chat--tool")


def notice_line(text: str) -> Static:
    return Static(Text(text), classes="chat--notice")
