import time
from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Markdown, Static

from buildbananas.core.jobs import describe
from buildbananas.core.models import Issue, split_discussion
from buildbananas.core.transcript import transcript
from buildbananas.state.store import CommentsFailed, Event, JobEnded, Notice, Store
from buildbananas.ui.board_rows import (
    age,
    group_name,
    group_of,
    group_of_key,
    matches,
    stage_name,
)
from buildbananas.ui.decide import Card, card
from buildbananas.ui.widgets.decide_view import ActionLine, DecideView

TABS = ("Decide", "Task", "Handoff", "Comments", "Log")
DECIDE, TASK, HANDOFF, COMMENTS, LOG = range(len(TABS))
SEPARATOR = "\n\n---\n\n"
AGE_TICK = 30.0


def render_issue(issue: Issue, agent: str | None) -> str:
    labels = ", ".join(issue.labels) or "no labels"
    agent_line = f"Agent: **{agent}**\n\n" if agent else ""
    blocked_line = (
        f"Blocked by **{', '.join(issue.blockers)}**\n\n" if issue.blockers else ""
    )
    updated = local_time(issue.updated_at)
    updated_part = f" · updated {updated}" if updated else ""
    return (
        f"# {issue.identifier} {issue.title}\n\n"
        f"**{issue.status}** · {issue.assignee} · {labels}{updated_part}\n\n"
        f"{agent_line}"
        f"{blocked_line}"
        f"{issue.description or '_No description._'}\n\n"
        f"{issue.url}"
    )


def local_time(iso: str) -> str:
    try:
        moment = datetime.fromisoformat(iso).astimezone()
    except ValueError:
        return ""
    return moment.strftime("%d %b %Y %H:%M")


class Detail(Vertical):
    """Tabs for the selected row, drawn from the store; the body is the focus target and scrolls.

    It redraws only when what it shows changes, so a refresh keeps the tab and the scroll position.
    """

    ALLOW_MAXIMIZE = True
    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "detail--tab",
        "detail--tab-active",
        "detail--count",
    }
    DEFAULT_CSS = """
    Detail > #detail-head { height: 1; padding: 0 1; color: $foreground; text-style: bold; }
    Detail > #detail-tabs { height: 1; padding: 0 1; }
    Detail > #detail-body { padding: 0 1; }
    Detail DecideView { padding-top: 1; }
    Detail:focus-within SectionRow.-cursor { background: $panel; }
    Detail MarkdownH1 { content-align: left middle; }
    Detail > .detail--tab { color: $text-muted; }
    Detail > .detail--tab-active { color: $foreground; text-style: underline; }
    Detail > .detail--count { color: $warning; }
    """

    def __init__(
        self,
        store: Store,
        project: str,
        key_for: Callable[[str], str | None] = lambda _: None,
        *,
        id: str | None = None,
    ) -> None:
        super().__init__(id=id)
        self.store = store
        self.project = project
        self.key_for = key_for
        self.tab = DECIDE
        self.key: str | None = None
        self.problem: str | None = None
        self.bar: Text | None = None
        self.source: str | None = None
        self.scroll_home_pending = False
        self.restoring: tuple[str, int] | None = None
        self.scroll_target: int | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="detail-head", markup=False)
        yield Static(id="detail-tabs", markup=False)
        with VerticalScroll(id="detail-body"):
            yield DecideView()
            yield Markdown()
        yield ActionLine(self.key_for, id="detail-actions")

    def on_mount(self) -> None:
        self.unsubscribe = self.store.subscribe(self.on_store)
        # Ages and a running agent's elapsed time move on their own.
        self.set_interval(AGE_TICK, self.sync)
        self.sync()

    def on_unmount(self) -> None:
        self.unsubscribe()

    def on_store(self, event: Event) -> None:
        if isinstance(event, CommentsFailed):
            self.show_problem(event.identifier, event.error)
        elif not isinstance(event, Notice | JobEnded):
            self.sync()

    @property
    def body(self) -> VerticalScroll:
        return self.query_one("#detail-body", VerticalScroll)

    @property
    def issue(self) -> Issue | None:
        return self.store.selected_issue

    @property
    def loading(self) -> bool:
        issue = self.issue
        return (
            issue is not None
            and issue.identifier not in self.store.comments
            and self.problem is None
        )

    @property
    def placeholder(self) -> bool:
        return self.tab in (HANDOFF, COMMENTS) and self.loading

    @property
    def scroll_position(self) -> int:
        """Where the body is, or is about to be once a restore lands."""
        if self.restoring:
            return self.restoring[1]
        if self.scroll_target is not None:
            return self.scroll_target
        return round(self.body.scroll_y)

    def restore(self, key: str | None, tab: int, scroll: int) -> None:
        """Open `tab`, and scroll to `scroll` once `key` shows real content."""
        self.tab = tab % len(TABS)
        self.restoring = (key, scroll) if key else None
        self.sync()

    def show_problem(self, identifier: str, problem: str) -> None:
        if self.key == identifier:
            self.problem = problem
            self.sync()

    def switch_tab(self, step: int) -> None:
        self.show_tab(self.tab + step)

    def show_tab(self, tab: int) -> None:
        self.tab = tab % len(TABS)
        self.sync(scroll_home=True)

    @property
    def decide(self) -> DecideView:
        return self.query_one(DecideView)

    @property
    def has_sections(self) -> bool:
        """The cursor moves between sections, rather than the body scrolling."""
        return self.tab == DECIDE and bool(self.decide.rows)

    def fold_problem(self) -> str | None:
        if self.issue is None:
            return "No task selected"
        if self.tab != DECIDE:
            return (
                f"Nothing to fold on the {TABS[self.tab]} tab: sections fold on Decide"
            )
        return None

    def toggle_section(self) -> str | None:
        return self.fold_problem() or self.decide.toggle()

    def fold_all(self, open_: bool) -> str | None:
        return self.fold_problem() or self.decide.set_all(open_)

    def sync(self, scroll_home: bool = False) -> None:
        if self.store.selected != self.key:
            self.key = self.store.selected
            self.problem = None
            self.scroll_target = None
            scroll_home = True
        if self.restoring and self.key is not None:
            key, y = self.restoring
            if key != self.key:
                self.restoring = None
            elif not self.placeholder:
                self.restoring = None
                self.scroll_target = y
                scroll_home = True
        self.show_titles()
        self.show_card()
        bar = self.tab_bar()
        if bar != self.bar:
            self.bar = bar
            self.query_one("#detail-tabs", Static).update(bar)
        source = self.content()
        if source == self.source and not scroll_home:
            return
        self.source = source
        # Kept until a render finishes: a newer render may replace the one that asked for it.
        self.scroll_home_pending |= scroll_home
        # A callable, not a coroutine: a render replaced before it starts is never created.
        self.run_worker(partial(self.write, source), group="detail", exclusive=True)

    async def write(self, source: str) -> None:
        body = self.body
        y = body.scroll_y
        # The log's newest lines are at the bottom: it opens there, and follows
        # them while you are there.
        following = self.tab == LOG and y >= body.max_scroll_y - 1
        await self.query_one(Markdown).update(source)
        # Scroll after the next refresh: until the new content is laid out, any y clamps to 0.
        if self.scroll_target is not None:
            self.scroll_home_pending = False
            body.call_after_refresh(self.land, self.scroll_target)
        elif self.scroll_home_pending and self.tab == LOG:
            self.scroll_home_pending = False
            body.call_after_refresh(body.scroll_end, animate=False, immediate=True)
        elif self.scroll_home_pending:
            self.scroll_home_pending = False
            body.scroll_home(animate=False, immediate=True)
        elif following:
            body.call_after_refresh(body.scroll_end, animate=False, immediate=True)
        else:
            body.call_after_refresh(body.scroll_to, y=y, animate=False, immediate=True)

    def land(self, y: int) -> None:
        # Selecting another task since the render cancels the restore.
        if self.scroll_target == y:
            self.scroll_target = None
            self.body.scroll_to(y=y, animate=False, immediate=True)

    def discussion(self) -> tuple[str | None, list[str]]:
        issue = self.issue
        comments = self.store.comments.get(issue.identifier, ()) if issue else ()
        handoff, feedback = split_discussion(comments)
        return handoff, [f"**{c.author}:** {c.body}" for c in feedback]

    def card(self) -> Card | None:
        issue = self.issue
        if issue is None:
            return None
        comments = self.store.comments.get(issue.identifier)
        return card(
            issue,
            self.store.workflow,
            self.store.agent(issue.identifier),
            comments,
            self.problem,
        )

    def show_card(self) -> None:
        issue = self.issue
        head = self.query_one("#detail-head", Static)
        head.display = issue is not None
        head.update(
            Text(issue.title if issue else "", no_wrap=True, overflow="ellipsis")
        )
        shown = self.card()
        decide = self.query_one(DecideView)
        on_decide = self.tab == DECIDE and shown is not None
        decide.display = on_decide
        self.query_one(Markdown).display = not on_decide
        decide.show(shown if on_decide else None, self.key)
        self.query_one(ActionLine).show(shown.actions if shown else ())

    def show_titles(self) -> None:
        self.border_title, self.border_subtitle = self.titles()

    def titles(self) -> tuple[str, str]:
        issue = self.issue
        if issue is None:
            group = group_of_key(self.key) if self.key else None
            return (group_name(group) if group else ""), ""
        job = self.store.agent(issue.identifier)
        cost = job.state.cost_usd if job else None
        meta = [age(issue.updated_at, time.time())]
        if cost is not None:
            meta.append(f"${cost:.2f}")
        return (
            f"{issue.identifier} · {stage_name(issue.stage)}",
            " · ".join(part for part in meta if part),
        )

    def tab_bar(self) -> Text:
        bar = Text(no_wrap=True, end="")
        if self.issue is None:
            return bar
        handoff, feedback = self.discussion()
        counts = {
            HANDOFF: "●" if handoff else "",
            COMMENTS: str(len(feedback)) if feedback else "",
        }
        for index, name in enumerate(TABS):
            if index:
                bar.append("   ")
            active = "detail--tab-active" if index == self.tab else "detail--tab"
            bar.append(name, self.get_component_rich_style(active, partial=True))
            if counts.get(index):
                bar.append(
                    f" {counts[index]}",
                    self.get_component_rich_style("detail--count", partial=True),
                )
        return bar

    def content(self) -> str:
        issue = self.issue
        if issue is None:
            return self.summary()
        if self.tab == DECIDE:
            return ""
        if self.tab == TASK:
            job = self.store.agent(issue.identifier)
            return render_issue(issue, describe(job, time.time()) if job else None)
        if self.tab == LOG:
            return self.log_text(issue)
        if self.problem and issue.identifier not in self.store.comments:
            return f"_Could not load comments: {self.problem}_"
        if self.loading:
            return "_Loading comments..._"
        handoff, feedback = self.discussion()
        if self.tab == HANDOFF:
            return handoff or "_No handoff yet._"
        return SEPARATOR.join(feedback) or "_No comments._"

    def log_text(self, issue: Issue) -> str:
        job = self.store.jobs.get(issue.identifier)
        if job is None:
            return f"_No agent has run on {issue.identifier} yet._"
        log = self.store.log
        same_run = log is not None and (log.identifier, log.started_at) == (
            issue.identifier,
            job.state.started_at,
        )
        return transcript(log.events if log and same_run else (), job)

    def summary(self) -> str:
        group = group_of_key(self.key) if self.key else None
        if group is not None:
            agents, board_filter = self.store.agents, self.store.filter
            count = sum(
                group_of(issue, agents.get(issue.identifier), self.store.workflow)
                == group
                for issue in self.store.issues.values()
                if matches(issue, board_filter)
            )
            return (
                f"# {group_name(group)}\n\n{count} {'task' if count == 1 else 'tasks'}"
            )
        sync = self.store.sync
        if sync.source == "none":
            if sync.error:
                return f"_Could not load tasks: {sync.error}_"
            return "_Loading tasks..._"
        if self.store.issues and self.store.filter.active:
            return "_No tasks match the filter. Esc on the board clears it._"
        return f"_No issues in **{self.project}**._"
