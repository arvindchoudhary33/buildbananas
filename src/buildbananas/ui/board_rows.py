"""The board as rows: stage headers, tasks and a fold row for closed tasks.

No Textual here, so the grouping and order can be tested on their own.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from buildbananas.core.models import GATE_STATUS, STAGES, WORKING_STATUS, Issue
from buildbananas.state.store import Filter

NO_STAGE = "-"
NO_FILTER = Filter()


@dataclass(frozen=True)
class StageRow:
    stage: str
    count: int
    waiting: int
    folded: bool

    @property
    def key(self) -> str:
        return f"stage:{self.stage}"


@dataclass(frozen=True)
class TaskRow:
    issue: Issue

    @property
    def key(self) -> str:
        return self.issue.identifier


@dataclass(frozen=True)
class ClosedRow:
    stage: str
    count: int
    open: bool

    @property
    def key(self) -> str:
        return f"closed:{self.stage}"


Row = StageRow | TaskRow | ClosedRow


def rank(issue: Issue, agents: Mapping[str, str]) -> int:
    if issue.status == GATE_STATUS:
        return 0
    if issue.identifier in agents:
        return 1
    if issue.status == WORKING_STATUS:
        return 2
    if issue.status_type == "unstarted":
        return 3
    return 4


def needs_you(issue: Issue, agent: str | None) -> bool:
    """Waiting for review, or an agent that stalled or failed and wants a decision."""
    return agent in ("stalled", "failed") or (
        agent is None and issue.status == GATE_STATUS
    )


def stages_of(issues: Collection[Issue]) -> tuple[str, ...]:
    extra = sorted({issue.stage for issue in issues} - set(STAGES))
    return (*STAGES, *extra)


def matches(issue: Issue, board_filter: Filter) -> bool:
    if board_filter.stage is not None and issue.stage != board_filter.stage:
        return False
    text = f"{issue.identifier} {issue.title} {issue.status}".lower()
    return all(word in text for word in board_filter.words)


def build_rows(
    issues: Collection[Issue],
    agents: Mapping[str, str],
    folded: Collection[str] = (),
    open_closed: Collection[str] = (),
    board_filter: Filter = NO_FILTER,
) -> list[Row]:
    rows: list[Row] = []
    issues = [issue for issue in issues if matches(issue, board_filter)]
    if not issues:
        return rows
    stages = stages_of(issues)
    if board_filter.active:
        stages = tuple(s for s in stages if any(i.stage == s for i in issues))
    # A search shows every match, so it opens what the folds would hide.
    if board_filter.words:
        folded, open_closed = (), stages
    for stage in stages:
        group = [issue for issue in issues if issue.stage == stage]
        is_folded = stage in folded
        waiting = sum(issue.status == GATE_STATUS for issue in group)
        rows.append(StageRow(stage, len(group), waiting, is_folded))
        if is_folded:
            continue
        active = sorted(
            (issue for issue in group if not issue.closed),
            key=lambda issue: rank(issue, agents),
        )
        rows.extend(TaskRow(issue) for issue in active)
        closed = [issue for issue in group if issue.closed]
        if closed:
            is_open = stage in open_closed
            rows.append(ClosedRow(stage, len(closed), is_open))
            if is_open:
                rows.extend(TaskRow(issue) for issue in closed)
    return rows


@dataclass(frozen=True)
class Badge:
    glyph: str
    tone: str
    label: str


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def badge(issue: Issue, agent: str | None, frame: int = 0) -> Badge:
    if agent == "running":
        return Badge(SPINNER[frame % len(SPINNER)], "work", "working")
    if agent == "stalled":
        return Badge("!", "review", "stalled")
    if agent == "failed":
        return Badge("✗", "review", "agent failed")
    if agent:
        return Badge("…", "muted", agent)
    if issue.status == GATE_STATUS:
        return Badge("●", "review", "review")
    if issue.status_type == "completed":
        return Badge("✓", "muted", issue.status.lower())
    if issue.status_type == "canceled":
        return Badge("⊘", "muted", issue.status.lower())
    if issue.status_type == "started":
        return Badge("◐", "work", issue.status.lower())
    return Badge("○", "todo", issue.status.lower())


def stage_of_key(key: str) -> str | None:
    """The stage of a stage or closed row's key; None for a task."""
    kind, _, stage = key.partition(":")
    return stage if kind in ("stage", "closed") and stage else None


def stage_name(stage: str) -> str:
    return "no stage" if stage == NO_STAGE else stage
