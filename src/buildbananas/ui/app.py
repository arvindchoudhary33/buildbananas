import asyncio
import contextlib
import os
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import ClassVar

from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import DataTable, Header, Input, Label, Markdown
from textual.widgets.data_table import CellDoesNotExist

from buildbananas.core.models import Issue
from buildbananas.services.linear import (
    WORKING_STATUS,
    LinearError,
    approve,
    check_gate,
    close_client,
    fetch_comments,
    fetch_discussion,
    fetch_issues,
    fetch_latest_handoff,
    finish_stage,
    reject,
    set_status,
)
from buildbananas.services.runner import (
    MAX_CONCURRENT_AGENTS,
    AgentError,
    AgentResult,
    build_build_prompt,
    build_design_prompt,
    run_build,
    run_design,
)
from buildbananas.services.worktree import WorktreeError, ensure_worktree, handoff_text
from buildbananas.ui.keys.bindings import BOARD, DEFAULT_BINDINGS, DETAIL, PANES
from buildbananas.ui.keys.engine import KeyEngine, PassThrough, Pending, Run
from buildbananas.ui.keys.keymap import default_path, load_keymap
from buildbananas.ui.keys.tokens import from_key
from buildbananas.ui.widgets.mode_line import ModeLine
from buildbananas.ui.widgets.which_key import WhichKey

WHICH_KEY_DELAY = 0.35
PENDING_TIMEOUT = 2.5


def render_issue(issue: Issue) -> str:
    labels = ", ".join(issue.labels) or "no labels"
    return (
        f"# {issue.identifier} {issue.title}\n\n"
        f"**{issue.status}** · {issue.assignee} · {labels}\n\n"
        f"{issue.description or '_No description._'}\n\n"
        f"{issue.url}"
    )


class RejectScreen(ModalScreen[str | None]):
    DEFAULT_CSS = """
    RejectScreen { align: center middle; }
    #reject-box {
        width: 70;
        height: auto;
        padding: 1 2;
        border: round $warning;
        background: $surface;
    }
    """
    BINDINGS: ClassVar = [("escape", "cancel", "Cancel")]

    def __init__(self, issue: Issue) -> None:
        super().__init__()
        self.issue = issue

    def compose(self) -> ComposeResult:
        with Vertical(id="reject-box"):
            yield Label(f"Reject {self.issue.identifier}: what should change?")
            yield Input(placeholder="Enter to send, Esc to cancel")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        comment = event.value.strip()
        if comment:
            self.dismiss(comment)

    def action_cancel(self) -> None:
        self.dismiss(None)


class BuildBananasApp(App):
    TITLE = "buildbananas"
    CSS = """
    #board { width: 2fr; }
    #detail { width: 3fr; padding: 0 1; }
    Screen { layers: base overlay; }
    """

    def __init__(
        self,
        api_key: str,
        project: str,
        repo: str | None,
        keymap_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.api_key = api_key
        self.project = project
        self.repo = repo
        self.issues: dict[str, Issue] = {}
        self.agents: dict[str, str] = {}
        self.slots = asyncio.Semaphore(MAX_CONCURRENT_AGENTS)
        bindings, self.keymap_errors = load_keymap(
            DEFAULT_BINDINGS, keymap_path or default_path()
        )
        self.keys = KeyEngine(bindings)
        self.commands: dict[str, Callable[[int | None], None]] = {
            "down": lambda count: self.move(count or 1),
            "up": lambda count: self.move(-(count or 1)),
            "top": lambda count: self.jump(count, end=False),
            "bottom": lambda count: self.jump(count, end=True),
            "half_page_down": lambda _: self.half_page(1),
            "half_page_up": lambda _: self.half_page(-1),
            "open": lambda _: self.focus_pane(DETAIL),
            "back": lambda _: self.focus_pane(BOARD),
            "focus_board": lambda _: self.focus_pane(BOARD),
            "focus_detail": lambda _: self.focus_pane(DETAIL),
            "next_pane": lambda _: self.cycle_pane(1),
            "prev_pane": lambda _: self.cycle_pane(-1),
            "run": lambda _: self.action_run(),
            "approve": lambda _: self.action_approve(),
            "reject": lambda _: self.action_reject(),
            "refresh": lambda _: self.action_refresh(),
            "quit": lambda _: self.exit(),
        }
        self._key_timers: list[Timer] = []
        self._which_key_options: tuple[tuple[str, str], ...] = ()

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield DataTable(id=BOARD, cursor_type="row", zebra_stripes=True)
            with VerticalScroll(id=DETAIL):
                yield Markdown()
        yield WhichKey()
        yield ModeLine()

    async def on_unmount(self) -> None:
        await close_client()

    def on_mount(self) -> None:
        self.sub_title = self.project
        table = self.query_one(DataTable)
        table.add_column("ID", key="id")
        table.add_column("Stage", key="stage")
        table.add_column("Status", key="status")
        table.add_column("Agent", key="agent")
        table.add_column("Title", key="title")
        table.focus()
        for error in self.keymap_errors:
            self.notify(error, title="Keymap", severity="warning", timeout=15)
        self.refresh_mode_line()
        self.action_refresh()

    async def on_event(self, event: events.Event) -> None:
        # Sees every key before bindings and the focused widget; modal screens keep their own keys.
        if (
            isinstance(event, events.Key)
            and not event.is_forwarded
            and not isinstance(self.screen, ModalScreen)
            and self.handle_key(event)
        ):
            self.app_focus = True
            event.stop()
            event.prevent_default()
            return
        await super().on_event(event)

    def handle_key(self, event: events.Key) -> bool:
        result = self.keys.feed(
            from_key(event.key, event.character), self.focused_pane()
        )
        self.stop_key_timers()
        which_key = self.query_one(WhichKey)
        if isinstance(result, Pending):
            self._which_key_options = result.options
            if which_key.display:
                self.show_which_key()
            else:
                self._key_timers.append(
                    self.set_timer(WHICH_KEY_DELAY, self.show_which_key)
                )
        else:
            which_key.hide()
        if self.keys.pending:
            self._key_timers.append(
                self.set_timer(PENDING_TIMEOUT, self.cancel_pending_keys)
            )
        if isinstance(result, Run):
            self.commands[result.command](result.count)
        self.refresh_mode_line()
        return not isinstance(result, PassThrough)

    def show_which_key(self) -> None:
        if self.keys.has_prefix:
            self.query_one(WhichKey).show_options(
                self.keys.pending, self._which_key_options
            )

    def cancel_pending_keys(self) -> None:
        self.stop_key_timers()
        self.keys.reset()
        self.query_one(WhichKey).hide()
        self.refresh_mode_line()

    def stop_key_timers(self) -> None:
        for timer in self._key_timers:
            timer.stop()
        self._key_timers.clear()

    def refresh_mode_line(self) -> None:
        issue = self.highlighted_issue()
        self.query_one(ModeLine).show_state(
            self.keys.mode.value,
            self.focused_pane() or "",
            issue.identifier if issue else "",
            self.keys.pending,
            self.keys.last,
        )

    def on_descendant_focus(self, _: events.DescendantFocus) -> None:
        self.refresh_mode_line()

    def focused_pane(self) -> str | None:
        node = self.focused
        while node is not None:
            if node.id in PANES:
                return node.id
            node = node.parent
        return None

    def focus_pane(self, pane: str) -> None:
        self.query_one(f"#{pane}").focus()

    def cycle_pane(self, step: int) -> None:
        current = self.focused_pane()
        position = PANES.index(current) if current in PANES else -1
        self.focus_pane(PANES[(position + step) % len(PANES)])

    def move(self, delta: int) -> None:
        pane = self.focused_pane()
        if pane == BOARD:
            table = self.query_one(DataTable)
            if table.row_count:
                row = max(0, min(table.cursor_row + delta, table.row_count - 1))
                table.move_cursor(row=row)
        elif pane == DETAIL:
            self.query_one(f"#{DETAIL}").scroll_relative(y=delta, animate=False)

    def jump(self, line: int | None, end: bool) -> None:
        pane = self.focused_pane()
        if pane == BOARD:
            table = self.query_one(DataTable)
            if table.row_count:
                last = table.row_count - 1
                row = line - 1 if line else (last if end else 0)
                table.move_cursor(row=max(0, min(row, last)))
        elif pane == DETAIL:
            detail = self.query_one(f"#{DETAIL}")
            if line:
                detail.scroll_to(y=line - 1, animate=False)
            elif end:
                detail.scroll_end(animate=False)
            else:
                detail.scroll_home(animate=False)

    def half_page(self, direction: int) -> None:
        pane = self.focused_pane()
        if pane is None:
            return
        height = self.query_one(f"#{pane}").scrollable_content_region.height
        self.move(direction * max(1, height // 2))

    def action_refresh(self) -> None:
        self.run_worker(self.load_issues(), exclusive=True)

    def action_approve(self) -> None:
        issue = self.highlighted_issue()
        if issue:
            self.run_worker(self.approve_issue(issue), exclusive=True)

    def action_reject(self) -> None:
        issue = self.highlighted_issue()
        if not issue:
            return
        try:
            check_gate(issue)
        except LinearError as error:
            self.notify(str(error), severity="warning", timeout=8)
            return

        def send(comment: str | None) -> None:
            if comment:
                self.run_worker(self.reject_issue(issue, comment), exclusive=True)

        self.push_screen(RejectScreen(issue), send)

    def action_run(self) -> None:
        issue = self.highlighted_issue()
        if not issue:
            return
        problem = self.cannot_run(issue)
        if problem:
            self.notify(problem, severity="warning", timeout=8)
            return
        self.set_agent(issue.identifier, "queued")
        self.run_worker(
            self.run_agent(issue),
            group=f"agent-{issue.identifier}",
            exit_on_error=False,
        )

    def cannot_run(self, issue: Issue) -> str | None:
        if issue.identifier in self.agents:
            return f"{issue.identifier} already has an agent ({self.agents[issue.identifier]})"
        if not self.repo or not os.path.isdir(self.repo):
            return "Set BUILDBANANAS_REPO in .env to the project folder the agents should work in"
        if issue.stage not in ("design", "build"):
            return "Only the design and build stages can run so far"
        if issue.status not in ("Todo", WORKING_STATUS):
            return f"{issue.identifier} is {issue.status}: approve or reject it first"
        return None

    def set_agent(self, identifier: str, state: str | None) -> None:
        if state:
            self.agents[identifier] = state
        else:
            self.agents.pop(identifier, None)
        with contextlib.suppress(CellDoesNotExist, NoMatches):
            self.query_one(DataTable).update_cell(identifier, "agent", state or "")

    async def run_agent(self, issue: Issue) -> None:
        role = "builder" if issue.stage == "build" else "designer"
        try:
            async with self.slots:
                self.set_agent(issue.identifier, "running")
                if role == "builder":
                    result = await self.build_stage(issue)
                else:
                    result = await self.design_stage(issue)
                await finish_stage(self.api_key, issue, role, result.text)
        except (LinearError, AgentError, WorktreeError) as error:
            self.notify(
                f"{issue.identifier}: {error}",
                title="Agent",
                severity="error",
                timeout=15,
            )
        else:
            self.notify(
                f"{issue.identifier} {issue.stage} ready for review (${result.cost_usd:.2f})"
            )
        finally:
            self.set_agent(issue.identifier, None)
        self.action_refresh()

    async def design_stage(self, issue: Issue) -> AgentResult:
        comments = await fetch_comments(self.api_key, issue)
        await self.mark_working(issue)
        return await run_design(self.repo or "", build_design_prompt(issue, comments))

    async def build_stage(self, issue: Issue) -> AgentResult:
        design = await fetch_latest_handoff(self.api_key, issue, "designer")
        if not design:
            raise LinearError(f"{issue.identifier} has no design comment to build from")
        comments = await fetch_comments(self.api_key, issue, handoffs=False)
        await self.mark_working(issue)
        worktree = await ensure_worktree(self.repo or "", issue.identifier)
        result = await run_build(
            str(worktree.path), build_build_prompt(issue, comments, design)
        )
        return AgentResult(await handoff_text(worktree, result.text), result.cost_usd)

    async def mark_working(self, issue: Issue) -> None:
        if issue.status != WORKING_STATUS:
            await set_status(self.api_key, issue, WORKING_STATUS)

    def highlighted_issue(self) -> Issue | None:
        table = self.query_one(DataTable)
        if not table.row_count:
            return None
        row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        return self.issues.get(row_key.value or "")

    async def approve_issue(self, issue: Issue) -> None:
        try:
            next_stage = await approve(self.api_key, issue)
        except LinearError as error:
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            return
        self.notify(f"{issue.identifier} approved, now in {next_stage}")
        await self.load_issues(select=issue.identifier)

    async def reject_issue(self, issue: Issue, comment: str) -> None:
        try:
            await reject(self.api_key, issue, comment)
        except LinearError as error:
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            return
        self.notify(f"{issue.identifier} sent back to {issue.stage}")
        await self.load_issues(select=issue.identifier)

    async def load_issues(self, select: str | None = None) -> None:
        try:
            issues = await fetch_issues(self.api_key, self.project)
        except LinearError as error:
            self.notify(str(error), title="Linear", severity="error", timeout=10)
            return

        table = self.query_one(DataTable)
        current = self.highlighted_issue()
        keep = select or (current.identifier if current else None)
        self.issues = {issue.identifier: issue for issue in issues}
        table.clear()
        for issue in issues:
            table.add_row(
                issue.identifier,
                issue.stage,
                issue.status,
                self.agents.get(issue.identifier, ""),
                issue.title,
                key=issue.identifier,
            )
        if keep in self.issues:
            table.move_cursor(row=table.get_row_index(keep))
        if not issues:
            await self.query_one(Markdown).update(f"_No issues in **{self.project}**._")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.refresh_mode_line()
        issue = self.issues.get(event.row_key.value or "")
        if issue:
            self.run_worker(
                partial(self.show_issue, issue), group="detail", exclusive=True
            )

    async def show_issue(self, issue: Issue) -> None:
        detail = self.query_one(Markdown)
        body = render_issue(issue)
        await detail.update(f"{body}\n\n---\n\n_Loading comments..._")
        try:
            handoff, feedback = await fetch_discussion(self.api_key, issue)
        except LinearError as error:
            await detail.update(f"{body}\n\n---\n\n_Could not load comments: {error}_")
            return
        sections = [body, handoff, "\n\n".join(feedback)]
        await detail.update("\n\n---\n\n".join(part for part in sections if part))
