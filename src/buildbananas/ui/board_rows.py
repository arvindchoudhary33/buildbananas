"""The board as rows: a header for each group of what you do next, its tasks, and a fold for done.

No Textual here, so the grouping and order can be tested on their own.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime

from buildbananas.core.jobs import DIED
from buildbananas.core.models import Issue
from buildbananas.core.workflow import Workflow
from buildbananas.state.store import Filter

NO_STAGE = "-"
NO_FILTER = Filter()

NEEDS_YOU = "needs you"
RUNNING = "running"
TODO = "todo"
GROUPS = (NEEDS_YOU, RUNNING, TODO)
DONE = "done"


@dataclass(frozen=True)
class GroupRow:
    group: str
    count: int
    folded: bool

    @property
    def key(self) -> str:
        return f"group:{self.group}"


@dataclass(frozen=True)
class DoneRow:
    count: int
    open: bool

    @property
    def key(self) -> str:
        return DONE


@dataclass(frozen=True)
class GapRow:
    """The blank line above a group; the cursor never stops on it."""

    before: str

    @property
    def key(self) -> str:
        return f"gap:{self.before}"


@dataclass(frozen=True)
class TaskRow:
    issue: Issue

    @property
    def key(self) -> str:
        return self.issue.identifier


Row = GroupRow | DoneRow | GapRow | TaskRow


def needs_you(issue: Issue, agent: str | None, workflow: Workflow) -> bool:
    """Waiting for review, or an agent that stalled or failed and wants a decision."""
    if issue.closed:
        return False
    return agent in ("stalled", "failed") or (
        agent is None and issue.status == workflow.gate
    )


def group_of(issue: Issue, agent: str | None, workflow: Workflow) -> str:
    if issue.closed:
        return DONE
    if needs_you(issue, agent, workflow):
        return NEEDS_YOU
    if agent in ("queued", "running"):
        return RUNNING
    return TODO


def matches(issue: Issue, board_filter: Filter) -> bool:
    if board_filter.stage is not None and issue.stage != board_filter.stage:
        return False
    text = f"{issue.identifier} {issue.title} {issue.status}".lower()
    return all(word in text for word in board_filter.words)


def build_rows(
    issues: Collection[Issue],
    agents: Mapping[str, str],
    workflow: Workflow,
    folded: Collection[str] = (),
    done_open: bool = False,
    board_filter: Filter = NO_FILTER,
) -> list[Row]:
    members: dict[str, list[Issue]] = {group: [] for group in (*GROUPS, DONE)}
    for issue in issues:
        if matches(issue, board_filter):
            members[group_of(issue, agents.get(issue.identifier), workflow)].append(
                issue
            )
    # A search shows every match, so it opens what the folds would hide.
    if board_filter.words:
        folded, done_open = (), True
    rows: list[Row] = []
    for group in GROUPS:
        # What needs you waits longest at the top; the rest show the latest first.
        tasks = sorted(
            members[group],
            key=lambda issue: issue.updated_at,
            reverse=group != NEEDS_YOU,
        )
        if not tasks:
            continue
        if rows:
            rows.append(GapRow(group))
        is_folded = group in folded
        rows.append(GroupRow(group, len(tasks), is_folded))
        if not is_folded:
            rows.extend(TaskRow(issue) for issue in tasks)
    done = sorted(members[DONE], key=lambda issue: issue.updated_at, reverse=True)
    if done:
        if rows:
            rows.append(GapRow(DONE))
        rows.append(DoneRow(len(done), done_open))
        if done_open:
            rows.extend(TaskRow(issue) for issue in done)
    return rows


@dataclass(frozen=True)
class Badge:
    glyph: str
    tone: str
    tag: str
    tag_tone: str = "muted"


def badge(
    issue: Issue, agent: str | None, workflow: Workflow, error: str | None = None
) -> Badge:
    stage = stage_name(issue.stage)
    if agent == "running":
        return Badge("◐", "work", stage)
    if agent == "queued":
        return Badge("…", "muted", "queued")
    if agent == "stalled":
        return Badge("◐", "review", "stalled", "review")
    if agent == "failed":
        return Badge("✕", "error", "died" if error == DIED else "failed", "error")
    if issue.status == workflow.gate and not issue.closed:
        return Badge("●", "review", "review")
    if issue.status_type == "completed":
        return Badge("✓", "muted", stage)
    if issue.status_type == "canceled":
        return Badge("⊘", "muted", stage)
    return Badge("○", "muted", stage)


def age(updated_at: str, now: float) -> str:
    """How long ago Linear's ISO time was; empty when unknown."""
    try:
        return short_age(now - datetime.fromisoformat(updated_at).timestamp())
    except ValueError:
        return ""


def short_age(seconds: float) -> str:
    """At most 3 characters: now, 5m, 3h, 2d, 6w, 1y."""
    minutes = int(seconds // 60)
    if minutes < 1:
        return "now"
    for unit, size in (("m", 60), ("h", 24), ("d", 7), ("w", 52)):
        if minutes < size:
            return f"{minutes}{unit}"
        minutes //= size
    return f"{minutes}y"


def group_of_key(key: str) -> str | None:
    """The group of a group or done row's key; None for a task."""
    if key == DONE:
        return DONE
    kind, _, group = key.partition(":")
    return group if kind == "group" and group in GROUPS else None


def group_name(group: str) -> str:
    return group.capitalize()


def stage_name(stage: str) -> str:
    return "no stage" if stage == NO_STAGE else stage
