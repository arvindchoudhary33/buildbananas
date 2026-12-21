"""Every project bananad knows, at the bottom of the app: open one to see its board."""

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from textual.app import ComposeResult
from textual.widget import AwaitMount

from buildbananas.bananad import wire
from buildbananas.bananad.remote import (
    PROJECTS,
    UNREADABLE,
    UNREADABLE_ERRORS,
    RemoteError,
    Session,
)
from buildbananas.core.commands import COMMANDS, OVERVIEW, Context, scoped
from buildbananas.ui.keyed_screen import KeyedScreen, check_handlers
from buildbananas.ui.keys.engine import KeyEngine, Mode
from buildbananas.ui.project_screen import ProjectScreen
from buildbananas.ui.widgets.project_list import ProjectList
from buildbananas.ui.widgets.toast import ToastBar
from buildbananas.ui.widgets.which_key import WhichKey

OVERVIEW_COMMANDS = scoped(COMMANDS, (OVERVIEW,))


class OverviewScreen(KeyedScreen):
    SELECTION_CHANGED = "The selected project changed"

    def __init__(
        self,
        session: Session,
        keys: KeyEngine,
        keymap_path: Path,
        keymap_errors: Sequence[str] = (),
        view_root: Path | None = None,
    ) -> None:
        super().__init__(keys, keymap_path, OVERVIEW_COMMANDS, keymap_errors)
        self.session = session
        self.view_root = view_root
        self.handlers = {
            "down": lambda count, _: self.projects.move(count or 1),
            "up": lambda count, _: self.projects.move(-(count or 1)),
            "top": lambda count, _: self.projects.move_to((count or 1) - 1),
            "bottom": lambda count, _: self.projects.move_to(
                count - 1 if count else len(self.projects.entries) - 1
            ),
            "open_project": lambda *_: self.open_selected(),
            "escape": lambda *_: None,
            "forget_project": lambda *_: self.forget_selected(),
            "help": lambda *_: self.open_help(),
            "quit": lambda *_: self.app.call_later(self.app.exit),
        }
        check_handlers(OVERVIEW_COMMANDS, self.handlers)
        self._unfollow: Callable[[], None] | None = None
        # An event came before the reply to subscribing, so the reply is older.
        self._heard = False

    def compose(self) -> ComposeResult:
        yield ProjectList(id=OVERVIEW)
        yield WhichKey()
        yield ToastBar()

    @property
    def projects(self) -> ProjectList:
        return self.query_one(ProjectList)

    def on_mount(self) -> None:
        self.projects.border_title = "projects"
        self.projects.focus()
        self.show_keymap_errors()
        self.run_worker(self.follow(), group="projects")

    def on_unmount(self) -> None:
        if self._unfollow is not None:
            self._unfollow()

    async def follow(self) -> None:
        try:
            await self.session.start()
            self._unfollow = self.session.follow(PROJECTS, self.heard)
            entries = await self.session.call("projects.subscribe")
        except RemoteError as error:
            self.app.exit(return_code=1, message=str(error))
            return
        if not self._heard:
            self.show(entries)

    def heard(self, event: dict[str, Any]) -> None:
        self._heard = True
        self.show(event["projects"])

    def show(self, data: Any) -> None:
        try:
            entries = [wire.project_entry_from(entry) for entry in data]
        except UNREADABLE_ERRORS as error:
            self.notify(UNREADABLE.format(error=error), severity="error")
            return
        self.projects.show(entries)

    def scope(self) -> str | None:
        return OVERVIEW

    def subject(self) -> str | None:
        entry = self.projects.selected
        return entry.path if entry else None

    def context(self) -> Context:
        return Context(repo=self.subject())

    def open_selected(self) -> None:
        entry = self.projects.selected
        if entry is None:
            return
        self.open(
            ProjectScreen(
                entry.path,
                entry.name,
                self.session,
                self.keys,
                self.keymap_path,
                view_root=self.view_root,
            )
        )

    def open(self, screen: ProjectScreen) -> AwaitMount:
        return self.app.push_screen(screen, self.closed_project)

    def closed_project(self, problem: str | None) -> None:
        """Back from a project: `problem` says why it could not open."""
        self.keys.enter(Mode.NORMAL)
        self.projects.focus()
        if problem:
            # Here, as the project's screen may not be gone yet.
            self.query_one(ToastBar).show(problem, "error")

    def forget_selected(self) -> None:
        entry = self.projects.selected
        if entry is not None:
            self.run_worker(self.forget(entry.path, entry.name), group="forget")

    async def forget(self, path: str, name: str) -> None:
        try:
            await self.session.call("projects.forget", project=path)
        except RemoteError as error:
            self.notify(str(error), severity="error")
            return
        self.notify(f"Forgot {name}")
