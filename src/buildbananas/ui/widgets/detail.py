from functools import partial
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Markdown, Static

from buildbananas.core.models import Issue

TABS = ("Task", "Handoff", "Comments", "Log")
TASK, HANDOFF, COMMENTS, LOG = range(len(TABS))
SEPARATOR = "\n\n---\n\n"


def render_issue(issue: Issue, agent: str | None) -> str:
    labels = ", ".join(issue.labels) or "no labels"
    agent_line = f"Agent: **{agent}**\n\n" if agent else ""
    return (
        f"# {issue.identifier} {issue.title}\n\n"
        f"**{issue.status}** · {issue.assignee} · {labels}\n\n"
        f"{agent_line}"
        f"{issue.description or '_No description._'}\n\n"
        f"{issue.url}"
    )


class Detail(Vertical):
    """Tabs for the selected task; the body is the focus target and scrolls."""

    ALLOW_MAXIMIZE = True
    COMPONENT_CLASSES: ClassVar[set[str]] = {
        "detail--tab",
        "detail--tab-active",
        "detail--count",
    }
    DEFAULT_CSS = """
    Detail > #detail-tabs { height: 1; padding: 0 1; }
    Detail > #detail-body { padding: 0 1; }
    Detail MarkdownH1 { content-align: left middle; }
    Detail > .detail--tab { color: $text-muted; }
    Detail > .detail--tab-active { color: $foreground; text-style: bold underline; }
    Detail > .detail--count { color: $warning; }
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.tab = TASK
        self.issue: Issue | None = None
        self.agent: str | None = None
        self.summary: str | None = "_Loading tasks..._"
        self.handoff: str | None = None
        self.feedback: list[str] = []
        self.problem: str | None = None
        self.loading = False

    def compose(self) -> ComposeResult:
        yield Static(id="detail-tabs", markup=False)
        with VerticalScroll(id="detail-body"):
            yield Markdown()

    def on_mount(self) -> None:
        self.redraw(scroll_home=True)

    @property
    def body(self) -> VerticalScroll:
        return self.query_one("#detail-body", VerticalScroll)

    def show_issue(self, issue: Issue, agent: str | None) -> None:
        self.issue, self.agent, self.summary = issue, agent, None
        self.handoff, self.feedback, self.problem = None, [], None
        self.loading = True
        self.redraw(scroll_home=True)

    def show_discussion(
        self, identifier: str, handoff: str | None, feedback: list[str]
    ) -> None:
        if self.issue and self.issue.identifier == identifier:
            self.handoff, self.feedback, self.loading = handoff, feedback, False
            self.redraw(scroll_home=self.tab != TASK)

    def show_problem(self, identifier: str, problem: str) -> None:
        if self.issue and self.issue.identifier == identifier:
            self.problem, self.loading = problem, False
            self.redraw(scroll_home=self.tab != TASK)

    def show_summary(self, summary: str) -> None:
        self.issue, self.agent, self.summary = None, None, summary
        self.loading = False
        self.redraw(scroll_home=True)

    def set_agent(self, agent: str | None) -> None:
        if self.issue and agent != self.agent:
            self.agent = agent
            self.redraw(scroll_home=False)

    def switch_tab(self, step: int) -> None:
        self.tab = (self.tab + step) % len(TABS)
        self.redraw(scroll_home=True)

    def redraw(self, scroll_home: bool) -> None:
        self.query_one("#detail-tabs", Static).update(self.tab_bar())
        # A callable, not a coroutine: a render replaced before it starts is never created.
        self.run_worker(
            partial(self.write, self.content(), scroll_home),
            group="detail",
            exclusive=True,
        )

    async def write(self, source: str, scroll_home: bool) -> None:
        await self.query_one(Markdown).update(source)
        if scroll_home:
            self.body.scroll_home(animate=False, immediate=True)

    def tab_bar(self) -> Text:
        counts = {
            HANDOFF: "●" if self.handoff else "",
            COMMENTS: str(len(self.feedback)) if self.feedback else "",
        }
        bar = Text(no_wrap=True, end="")
        if self.issue is None:
            return bar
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
        if self.issue is None:
            return self.summary or ""
        if self.tab == TASK:
            return render_issue(self.issue, self.agent)
        if self.tab == LOG:
            return "_No job log yet._"
        if self.loading:
            return "_Loading comments..._"
        if self.problem:
            return f"_Could not load comments: {self.problem}_"
        if self.tab == HANDOFF:
            return self.handoff or "_No handoff yet._"
        return SEPARATOR.join(self.feedback) or "_No comments._"
