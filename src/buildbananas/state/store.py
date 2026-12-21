"""Issues, jobs, comments and the selection, held once; listeners hear what changed.

No Textual here: the UI subscribes, and later the job layer and the chat read the same state.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from buildbananas.core.jobs import Job, shown
from buildbananas.core.models import Comment, Issue, needs_you
from buildbananas.core.workflow import Workflow

Source = Literal["none", "cached", "live"]
Severity = Literal["information", "warning", "error"]


@dataclass(frozen=True)
class IssuesChanged:
    changed: frozenset[str]
    removed: frozenset[str]


@dataclass(frozen=True)
class JobChanged:
    identifier: str


@dataclass(frozen=True)
class CommentsChanged:
    identifier: str


@dataclass(frozen=True)
class CommentsFailed:
    """The task's comments could not be loaded, and none were loaded before."""

    identifier: str
    error: str


@dataclass(frozen=True)
class Notice:
    """Something to tell the user, from work that ran out of their sight."""

    text: str
    severity: Severity = "information"


@dataclass(frozen=True)
class JobEnded:
    """A job finished, failed or stopped, told once even across restarts."""

    job: Job


@dataclass(frozen=True)
class TaskCreated:
    """A task was just created here: a front end may want to show it."""

    identifier: str


@dataclass(frozen=True)
class LogChanged:
    identifier: str


@dataclass(frozen=True)
class JobLog:
    """What one run of a task's job wrote to `events.jsonl` so far."""

    identifier: str
    # The run it belongs to: a new job on the task starts a new log.
    started_at: float
    events: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class SelectionChanged:
    key: str | None


@dataclass(frozen=True)
class SyncChanged:
    pass


@dataclass(frozen=True)
class FilterChanged:
    pass


@dataclass(frozen=True)
class FinishingChanged:
    pass


Event = (
    IssuesChanged
    | JobChanged
    | CommentsChanged
    | CommentsFailed
    | Notice
    | JobEnded
    | TaskCreated
    | LogChanged
    | SelectionChanged
    | SyncChanged
    | FilterChanged
    | FinishingChanged
)
Listener = Callable[[Event], None]


@dataclass(frozen=True)
class Sync:
    """Where the issues on screen came from, and how the last refresh went."""

    source: Source = "none"
    fetched_at: float | None = None
    refreshing: bool = False
    error: str | None = None


@dataclass(frozen=True)
class Filter:
    """Which tasks the board shows: every word of `text`, and one stage or all."""

    text: str = ""
    stage: str | None = None

    @property
    def words(self) -> tuple[str, ...]:
        return tuple(self.text.lower().split())

    @property
    def active(self) -> bool:
        return bool(self.words) or self.stage is not None

    def shows(self, issue: Issue) -> bool:
        if self.stage is not None and issue.stage != self.stage:
            return False
        text = f"{issue.identifier} {issue.title} {issue.status}".lower()
        return all(word in text for word in self.words)


@dataclass(frozen=True)
class Counts:
    """A project at a glance: its agents at work, and what waits for you."""

    running: int = 0
    # At the gate for your review.
    waiting: int = 0
    # An agent that stalled or failed.
    failed: int = 0


@dataclass(frozen=True)
class ProjectEntry:
    """A project in the list of every project: its counts, or why it did not load."""

    path: str
    name: str
    counts: Counts | None
    error: str | None


class Store:
    def __init__(self, workflow: Workflow) -> None:
        # The project's statuses, which say what each issue's status means.
        self.workflow = workflow
        self.issues: dict[str, Issue] = {}
        self.jobs: dict[str, Job] = {}
        self.comments: dict[str, tuple[Comment, ...]] = {}
        # Only the selected task's: a log can be long, and only one is on screen.
        self.log: JobLog | None = None
        self.selected: str | None = None
        self.sync = Sync()
        self.filter = Filter()
        # Tasks a run or a close is taking through its steps.
        self.finishing: frozenset[str] = frozenset()
        self._listeners: list[Listener] = []

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _emit(self, event: Event) -> None:
        for listener in list(self._listeners):
            listener(event)

    @property
    def selected_issue(self) -> Issue | None:
        return self.issues.get(self.selected) if self.selected else None

    def set_issues(
        self, issues: Iterable[Issue], source: Source, fetched_at: float
    ) -> None:
        new = {issue.identifier: issue for issue in issues}
        changed = frozenset(
            i for i, issue in new.items() if self.issues.get(i) != issue
        )
        removed = frozenset(self.issues.keys() - new.keys())
        self.issues = new
        self.sync = Sync(source, fetched_at, refreshing=self.sync.refreshing)
        if changed or removed:
            self._emit(IssuesChanged(changed, removed))
        self._emit(SyncChanged())

    def start_refresh(self) -> None:
        self.set_sync(replace(self.sync, refreshing=True))

    def end_refresh(self, error: str | None = None) -> None:
        self.set_sync(replace(self.sync, refreshing=False, error=error))

    def set_sync(self, sync: Sync) -> None:
        if sync != self.sync:
            self.sync = sync
            self._emit(SyncChanged())

    def set_jobs(self, jobs: Mapping[str, Job]) -> None:
        changed = sorted(
            i for i in jobs.keys() | self.jobs.keys() if jobs.get(i) != self.jobs.get(i)
        )
        self.jobs = dict(jobs)
        for identifier in changed:
            self._emit(JobChanged(identifier))

    def agent(self, identifier: str) -> Job | None:
        """The job to show for a task, if any."""
        job = self.jobs.get(identifier)
        issue = self.issues.get(identifier)
        return job if job and issue and shown(job, issue) else None

    @property
    def agents(self) -> dict[str, str]:
        """Status of every job shown on the board, by task."""
        return {
            identifier: job.status
            for identifier in self.jobs
            if (job := self.agent(identifier))
        }

    @property
    def busy(self) -> dict[str, str]:
        """Status of every job still going; a task with one cannot run again."""
        return {i: job.status for i, job in self.jobs.items() if job.active}

    @property
    def counts(self) -> Counts:
        running = waiting = failed = 0
        agents = self.agents
        for issue in self.issues.values():
            if issue.closed:
                continue
            agent = agents.get(issue.identifier)
            if agent in ("queued", "running"):
                running += 1
            elif needs_you(issue, agent, self.workflow):
                if agent is None:
                    waiting += 1
                else:
                    failed += 1
        return Counts(running, waiting, failed)

    def set_comments(self, identifier: str, comments: Sequence[Comment]) -> None:
        stored = tuple(comments)
        if self.comments.get(identifier) != stored:
            self.comments[identifier] = stored
            self._emit(CommentsChanged(identifier))

    def prime_comments(self, identifier: str, comments: Sequence[Comment]) -> None:
        """Cached comments, kept only if nothing fresher arrived first."""
        if identifier not in self.comments:
            self.set_comments(identifier, comments)

    def comments_failed(self, identifier: str, error: str) -> None:
        self._emit(CommentsFailed(identifier, error))

    def notice(self, text: str, severity: Severity = "information") -> None:
        self._emit(Notice(text, severity))

    def job_ended(self, job: Job) -> None:
        self._emit(JobEnded(job))

    def task_created(self, identifier: str) -> None:
        self._emit(TaskCreated(identifier))

    def add_log(
        self,
        identifier: str,
        started_at: float,
        events: Sequence[dict[str, Any]],
        restart: bool = False,
    ) -> None:
        """Append to the log of that run; another run, or `restart`, starts it over."""
        log = self.log
        run = (identifier, started_at)
        if restart or log is None or (log.identifier, log.started_at) != run:
            log = JobLog(identifier, started_at)
        elif not events:
            return
        self.log = replace(log, events=log.events + tuple(events))
        self._emit(LogChanged(identifier))

    def set_finishing(self, finishing: frozenset[str]) -> None:
        if finishing != self.finishing:
            self.finishing = finishing
            self._emit(FinishingChanged())

    def start_finishing(self, identifier: str) -> None:
        self.set_finishing(self.finishing | {identifier})

    def end_finishing(self, identifier: str) -> None:
        self.set_finishing(self.finishing - {identifier})

    def select(self, key: str | None) -> None:
        if key != self.selected:
            self.selected = key
            self._emit(SelectionChanged(key))

    def set_filter(self, board_filter: Filter) -> None:
        if board_filter != self.filter:
            self.filter = board_filter
            self._emit(FilterChanged())
