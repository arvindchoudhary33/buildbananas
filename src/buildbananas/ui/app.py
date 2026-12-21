from pathlib import Path
from typing import ClassVar

from textual import events
from textual.app import App
from textual.notifications import SeverityLevel
from textual.screen import ModalScreen, Screen

from buildbananas.bananad.client import Client
from buildbananas.bananad.remote import Connect, Session
from buildbananas.core.commands import COMMANDS
from buildbananas.ui.keyed_screen import KeyedScreen
from buildbananas.ui.keys.engine import KeyEngine
from buildbananas.ui.keys.keymap import default_bindings, default_path, load_keymap
from buildbananas.ui.overview_screen import OverviewScreen
from buildbananas.ui.project_screen import ProjectScreen
from buildbananas.ui.theme import ROSE_PINE
from buildbananas.ui.widgets.question_dialog import QuestionDialog
from buildbananas.ui.widgets.toast import ToastBar

CTRL_BRACKET = "ctrl+left_square_bracket"


class BuildBananasApp(App):
    TITLE = "buildbananas"
    ALLOW_IN_MAXIMIZED_VIEW: ClassVar[str] = "#status, WhichKey, ToastBar"
    ESCAPE_TO_MINIMIZE: ClassVar[bool] = False
    CSS = """
    Screen { layers: base overlay; color: $text-normal; }
    #board { width: 36%; }
    #right { width: 1fr; }
    #chat { display: none; }
    #board, #detail, #chat, #overview {
        border: round $border-blurred;
        border-title-color: $text-muted;
        border-subtitle-color: $text-muted;
    }
    #board:focus, #detail:focus-within, #chat:focus-within, #overview:focus {
        border: round $border;
        border-title-color: $border;
    }
    #board.-maximized, #detail.-maximized, #chat.-maximized {
        width: 1fr;
        height: 1fr;
    }
    #status { dock: bottom; height: auto; }
    """

    def __init__(
        self,
        path: str | None,
        connect: Connect = Client.connect,
        keymap_path: Path | None = None,
        state_root: Path | None = None,
        folder: str = TITLE,
    ) -> None:
        """`path`: a folder in the repo to show first, over the list of every
        project; None starts on that list."""
        super().__init__()
        self.register_theme(ROSE_PINE)
        self.theme = ROSE_PINE.name
        self.session = Session(connect)
        keymap_path = keymap_path or default_path()
        bindings, keymap_errors = load_keymap(default_bindings(COMMANDS), keymap_path)
        self.keys = KeyEngine(bindings)
        # Told on the screen you see first.
        self.start_screen = (
            ProjectScreen(
                path,
                folder,
                self.session,
                self.keys,
                keymap_path,
                keymap_errors,
                state_root,
            )
            if path
            else None
        )
        self.overview = OverviewScreen(
            self.session,
            self.keys,
            keymap_path,
            () if self.start_screen else keymap_errors,
            state_root,
        )

    def get_default_screen(self) -> Screen:
        return self.overview

    async def on_mount(self) -> None:
        if self.start_screen is not None:
            await self.overview.open(self.start_screen)

    @property
    def keyed_screen(self) -> KeyedScreen:
        """The screen your keys go to, even under a dialog or help."""
        for screen in reversed(self.screen_stack):
            # One pushed but not composed yet has no keys or toasts of its own.
            if isinstance(screen, KeyedScreen) and screen.is_mounted:
                return screen
        return self.overview

    @property
    def project_screen(self) -> ProjectScreen | None:
        """The project shown, or the one the app starts on until it shows."""
        for screen in reversed(self.screen_stack):
            if isinstance(screen, ProjectScreen):
                return screen
        start = self.start_screen
        return start if start and not start.is_mounted else None

    @property
    def question(self) -> QuestionDialog | None:
        return self.screen if isinstance(self.screen, QuestionDialog) else None

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None:
        """One toast at a time, timed by its kind; a message says it all, without a title."""
        self.keyed_screen.query_one(ToastBar).show(message, severity)

    def exit(self, *args, **kwargs) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, ProjectScreen):
                screen.save_view()
        super().exit(*args, **kwargs)

    async def on_unmount(self) -> None:
        await self.session.close()

    async def on_event(self, event: events.Event) -> None:
        # Under the kitty keyboard protocol Ctrl-[ is its own key, not Escape as in vim.
        if isinstance(event, events.Key) and event.key == CTRL_BRACKET:
            event = events.Key("escape", "\x1b")
        # Sees every key before bindings and the focused widget; other modal screens keep their own keys.
        screen = self.keyed_screen
        if isinstance(event, events.Key) and not event.is_forwarded:
            question = self.question
            if question or not isinstance(self.screen, ModalScreen):
                toasts = screen.query_one(ToastBar)
                if toasts.sticky:
                    toasts.hide()
                if question.take_key(event) if question else screen.feed_key(event):
                    self.app_focus = True
                    event.stop()
                    event.prevent_default()
                    return
        if isinstance(event, events.MouseEvent) and self.hits_removed_widget(event):
            return
        await super().on_event(event)

    def hits_removed_widget(self, event: events.MouseEvent) -> bool:
        """Textual keeps a removed widget on the screen map until the next redraw, and
        a click on it crashes, as on a toast that just went away. Remove once fixed:
        https://github.com/Textualize/textual/issues/6643
        """
        widget, _ = self.screen.get_widget_and_offset_at(event.x, event.y)
        return widget is not None and not widget.is_attached
