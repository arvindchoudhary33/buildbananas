from textual import events
from textual.message import Message
from textual.widgets import TextArea

PLACEHOLDER = "Enter sends · Shift+Enter newline · Esc leaves · Ctrl-g opens $EDITOR"


class ChatInput(TextArea):
    """The message box: a plain prompt, where the app handles Enter and Esc."""

    DEFAULT_CSS = """
    ChatInput { height: auto; max-height: 8; }
    """

    class EditorRequested(Message):
        pass

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(compact=True, placeholder=PLACEHOLDER, id=id)

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "ctrl+g":
            event.stop()
            event.prevent_default()
            self.post_message(self.EditorRequested())
            return
        if event.key == "shift+enter":
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        await super()._on_key(event)
