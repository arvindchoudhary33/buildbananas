"""A project's tasks: loading them from Linear, and the actions on them.

No Textual, so any front end can run them. It tells the user things through the
store (`Notice`, `CommentsFailed`), and runs background work through `spawn`.
"""

import asyncio
import time
from collections.abc import Callable, Coroutine
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from buildbananas.core.jobs import DIED, Job, stop_note, superseded
from buildbananas.core.models import STAGES, Comment, Issue, latest_handoff, role_of
from buildbananas.core.workflow import Workflow
from buildbananas.services.jobs import (
    JobControlError,
    cancel_job,
    read_jobs,
    settle_death,
    start_job,
)
from buildbananas.services.linear import (
    LinearError,
    add_comment,
    approve,
    create_issue,
    fetch_comments,
    fetch_issue,
    fetch_issues,
    record_stop,
    reject,
    set_status,
)
from buildbananas.services.worktree import WorktreeError, check_handoff
from buildbananas.state import job_files
from buildbananas.state.cache import Cache
from buildbananas.state.files import WriteError
from buildbananas.state.store import Store

Work = Callable[[], Coroutine[Any, Any, None]]


class Spawn(Protocol):
    """Runs `work` in the background, in `group`. When `exclusive`, it cancels the
    group's work still running. An error that escapes `fatal` work is a bug, and
    ends the front end; other work handles its own."""

    def __call__(
        self, work: Work, group: str, *, exclusive: bool = False, fatal: bool = True
    ) -> None: ...


VERIFIED_CHANGED = (
    "The worktree of {identifier} changed since it was verified: send it back to "
    "build with x"
)
# A job gets TimeoutStopSec (60s) to stop, then a few seconds to record it.
STOP_WAIT_SECONDS = 90.0
STOP_POLL_SECONDS = 0.5


class StepError(Exception):
    """A step that cannot go on; the message says why, and what to do."""


class TaskService:
    def __init__(
        self,
        api_key: str,
        workflow: Workflow,
        repo: str | None,
        store: Store,
        cache: Cache,
        jobs_root: Path,
        stall_minutes: int,
        spawn: Spawn,
    ) -> None:
        self.api_key = api_key
        self.workflow = workflow
        self.repo = repo
        self.store = store
        self.cache = cache
        self.jobs_root = jobs_root
        self.stall_minutes = stall_minutes
        self.spawn = spawn
        # Jobs asked to stop, so a poll does not stop them again.
        self.stopping: set[str] = set()
        # Tasks a run or a close is taking through its steps.
        self.finishing: set[str] = set()
        self.write_warned = False
        self.polling = False
        self.poll_warned = False
        # When each job's ending was last told, so it is told once.
        self.notified: dict[str, float] = {}
        # Where the selected task's log was read up to: task, job run, offset.
        self.log_read: tuple[str, float, int] | None = None
        # The job poll and a new selection both read it: one at a time, or both
        # would read from the same offset and add its events twice.
        self.log_lock = asyncio.Lock()

    def refresh(self) -> None:
        self.spawn(self.load_issues, "issues", exclusive=True)

    async def load_issues(self) -> None:
        self.store.start_refresh()
        try:
            issues = await fetch_issues(
                self.api_key, self.workflow.project, self.workflow.team
            )
        except LinearError as error:
            self.store.end_refresh(str(error))
            self.store.notice(str(error), "error")
            return
        fetched_at = time.time()
        self.store.set_issues(issues, "live", fetched_at)
        self.store.end_refresh()
        self.write_file(lambda: self.cache.save_issues(issues, fetched_at))

    def load_cache(self) -> None:
        cached = self.cache.load_issues()
        if cached is None:
            return
        issues, saved_at = cached
        self.store.set_issues(issues, "cached", saved_at)
        self.spawn(partial(self.load_cached_comments, issues), "cache")

    async def load_cached_comments(self, issues: list[Issue]) -> None:
        for issue in issues:
            comments = await asyncio.to_thread(
                self.cache.load_comments, issue.identifier
            )
            if comments is not None:
                self.store.prime_comments(issue.identifier, comments)

    async def fetch_comments(self, issue: Issue) -> list[Comment]:
        """Always from Linear; the store and the cache take the fresh copy."""
        comments = await fetch_comments(self.api_key, issue)
        self.store.set_comments(issue.identifier, comments)
        self.write_file(lambda: self.cache.save_comments(issue.identifier, comments))
        return comments

    def reload_comments(self, issue: Issue, group: str | None = None) -> None:
        """In the background. Each task has its own group unless one is given:
        the selected task shares one, so moving on cancels the last fetch."""
        self.spawn(
            partial(self.load_discussion, issue),
            group or f"comments-{issue.identifier}",
            exclusive=True,
        )

    async def load_discussion(self, issue: Issue) -> None:
        try:
            await self.fetch_comments(issue)
        except LinearError as error:
            if issue.identifier in self.store.comments:
                self.store.notice(
                    f"{issue.identifier}: could not refresh comments: {error}",
                    "warning",
                )
            else:
                self.store.comments_failed(issue.identifier, str(error))

    def write_file(self, write: Callable[[], None]) -> None:
        """Saves are a convenience, so a failed one warns once and goes on."""
        try:
            write()
        except WriteError as error:
            if not self.write_warned:
                self.write_warned = True
                self.store.notice(str(error), "warning")

    async def approve(self, issue: Issue) -> str:
        if issue.stage in ("build", "verify"):
            await self.check_worktree(issue)
        moved = await approve(self.api_key, self.workflow, issue)
        await self.load_issues()
        if moved == self.workflow.done:
            return f"{issue.identifier} approved, now {moved}"
        return f"{issue.identifier} approved, now in {moved}"

    async def check_worktree(self, issue: Issue) -> None:
        """Approve passes only the code Linear describes, never later edits."""
        if not self.repo:
            raise WorktreeError(
                f"No repo is set, so the {issue.stage} of {issue.identifier} "
                "cannot be checked"
            )
        comments = await self.fetch_comments(issue)
        if issue.stage == "build":
            handoff = latest_handoff(comments, "builder")
            await check_handoff(self.repo, issue.identifier, handoff)
        else:
            handoff = latest_handoff(comments, "verifier")
            await check_handoff(self.repo, issue.identifier, handoff, VERIFIED_CHANGED)

    async def reject(self, issue: Issue, comment: str) -> str:
        back = await reject(self.api_key, self.workflow, issue, comment)
        self.reload_comments(issue)
        await self.load_issues()
        return f"{issue.identifier} sent back to {back}"

    async def comment(self, issue: Issue, body: str) -> str:
        await add_comment(self.api_key, issue, body)
        self.reload_comments(issue)
        return f"Commented on {issue.identifier}"

    async def create(self, title: str, description: str = "") -> str:
        identifier = await create_issue(self.api_key, self.workflow, title, description)
        await self.load_issues()
        self.store.task_created(identifier)
        done = f"Created {identifier}: {title}"
        issue = self.store.issues.get(identifier)
        if issue and not self.store.filter.shows(issue):
            return f"{done} (hidden by the filter)"
        return done

    async def approved_gate(self, identifier: str) -> Issue:
        """Approve the stage as Linear has it now; returns the task at the next one."""
        issue = self.store.issues.get(identifier)
        if issue is None:
            raise StepError(f"{identifier} is no longer on the board")
        await self.approve(issue)
        next_stage = STAGES[STAGES.index(issue.stage) + 1]
        moved = self.store.issues.get(identifier)
        if moved is None or moved.stage != next_stage:
            raise StepError(
                f"Linear does not show {identifier} in {next_stage} yet: refresh with "
                f"R, then press s to start the {role_of(next_stage)}"
            )
        return moved

    async def start(self, issue: Issue) -> str | None:
        """Start the stage agent; returns a warning to show, if any."""
        # `s` is refused without a repo, so it is set here.
        assert self.repo is not None
        warning = await start_job(self.jobs_root, self.repo, issue)
        self.poll_jobs()
        return warning

    async def close(self, issue: Issue) -> str:
        identifier = issue.identifier
        self.finishing.add(identifier)
        try:
            if identifier in self.store.busy:
                self.store.notice(
                    f"Stopping the agent on {identifier}, then closing it…"
                )
                await self.stop(identifier, "stopped to close the task")
                await self.until_stopped(identifier)
            await set_status(self.api_key, issue, self.workflow.canceled)
        finally:
            self.finishing.discard(identifier)
        await self.load_issues()
        return f"{identifier} closed ({self.workflow.canceled})"

    async def stop(self, identifier: str, reason: str) -> str:
        self.stopping.add(identifier)
        try:
            await cancel_job(self.jobs_root, identifier, reason)
        except JobControlError:
            self.stopping.discard(identifier)
            raise
        return f"Stopping the agent on {identifier}: {reason}"

    async def until_stopped(self, identifier: str) -> None:
        """Wait for the job to end, so nothing it records lands after you."""
        try:
            async with asyncio.timeout(STOP_WAIT_SECONDS):
                while identifier in self.store.busy:
                    self.poll_jobs()
                    await asyncio.sleep(STOP_POLL_SECONDS)
        except TimeoutError:
            raise JobControlError(
                f"The agent on {identifier} did not stop within "
                f"{STOP_WAIT_SECONDS:.0f}s, so {identifier} was not closed"
            ) from None

    async def stop_and_tell(self, identifier: str, reason: str) -> None:
        try:
            self.store.notice(await self.stop(identifier, reason))
        except JobControlError as error:
            self.store.notice(str(error), "error")

    def poll_jobs(self) -> None:
        if not self.polling:
            self.polling = True
            self.spawn(self.load_jobs, "jobs", fatal=False)

    async def load_jobs(self) -> None:
        # One poll at a time, or two could announce the same ending.
        try:
            found = await read_jobs(self.jobs_root, self.stall_minutes)
            # The jobs folder is shared by every project: only this one's tasks
            # are its to settle, stop and announce.
            mine = {i: job for i, job in found.items() if i in self.store.issues}
            jobs = await self.settle_deaths(mine)
            self.store.set_jobs(jobs)
            await self.follow_log()
            self.stopping &= {i for i, job in jobs.items() if job.active}
            await self.reconcile(jobs)
            await self.announce(jobs)
        except JobControlError as error:
            if not self.poll_warned:
                self.poll_warned = True
                self.store.notice(str(error), "error")
        finally:
            self.polling = False

    async def settle_deaths(self, jobs: dict[str, Job]) -> dict[str, Job]:
        """A dead job cannot record its own ending, so the service does, once."""
        settled = dict(jobs)
        for identifier, job in jobs.items():
            if job.error == DIED and job.state.state != "failed":
                settled[identifier] = dead = await settle_death(self.jobs_root, job)
                self.spawn(
                    partial(self.record_death, dead),
                    f"agent-{identifier}",
                    fatal=False,
                )
        return settled

    async def record_death(self, job: Job) -> None:
        identifier = job.state.identifier
        try:
            await record_stop(
                self.api_key, self.workflow, identifier, stop_note(job.state, DIED)
            )
        except LinearError as error:
            self.store.notice(
                f"Could not record in Linear that the agent on {identifier} died: {error}",
                "error",
            )
            return
        self.refresh()
        issue = self.store.issues.get(identifier)
        if issue:
            self.reload_comments(issue)

    async def reconcile(self, jobs: dict[str, Job]) -> None:
        # Cached issues can be hours old, so only Linear's answer may stop a job.
        if self.store.sync.source != "live":
            return
        for identifier, job in jobs.items():
            if identifier in self.stopping:
                continue
            if not superseded(job, self.store.issues.get(identifier)):
                continue
            # The board refreshes only after your own actions, so a task changed
            # elsewhere looks moved on: ask Linear before stopping its job.
            try:
                issue = await fetch_issue(self.api_key, identifier)
            except LinearError:
                continue
            if reason := superseded(job, issue):
                await self.stop_and_tell(identifier, reason)
            else:
                self.refresh()

    async def announce(self, jobs: dict[str, Job]) -> None:
        """Tell once how each job ended, including jobs that ended while no front
        end was open."""
        for identifier, job in jobs.items():
            finished_at = job.state.finished_at
            if finished_at is None or self.notified.get(identifier) == finished_at:
                continue
            told = await asyncio.to_thread(
                job_files.load_notified, self.jobs_root, identifier
            )
            self.notified[identifier] = finished_at
            if told == finished_at:
                continue
            self.write_file(
                partial(
                    job_files.save_notified, self.jobs_root, identifier, finished_at
                )
            )
            self.store.job_ended(job)
            issue = self.store.issues.get(identifier)
            self.refresh()
            if issue:
                self.reload_comments(issue)

    async def follow_log(self) -> None:
        """Read what the selected task's job wrote since the last read."""
        async with self.log_lock:
            await self.read_log()

    async def read_log(self) -> None:
        issue = self.store.selected_issue
        job = self.store.jobs.get(issue.identifier) if issue else None
        if issue is None or job is None:
            return
        identifier, started_at = issue.identifier, job.state.started_at
        read = self.log_read
        offset = read[2] if read and read[:2] == (identifier, started_at) else 0
        stamp = await asyncio.to_thread(
            job_files.events_stamp, self.jobs_root, identifier
        )
        # A file smaller than what was read is a new run's, even if its state
        # has not been read yet.
        restart = offset == 0 or (stamp is not None and stamp[0] < offset)
        if restart:
            offset = 0
        events, offset = await asyncio.to_thread(
            job_files.read_events, self.jobs_root, identifier, offset
        )
        # The selection may have moved on while the file was read.
        if self.store.selected != identifier:
            return
        self.log_read = (identifier, started_at, offset)
        self.store.add_log(identifier, started_at, events, restart=restart)
