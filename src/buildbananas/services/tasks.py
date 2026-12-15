"""A project's tasks: loading them from Linear, and the actions on them.

No Textual, so any front end can run them. It tells the user things through the
store (`Notice`, `CommentsFailed`), and runs background work through `spawn`.
"""

import asyncio
import time
from collections.abc import Callable, Coroutine
from functools import partial
from pathlib import Path
from typing import Any

from buildbananas.core.models import Comment, Issue, latest_handoff
from buildbananas.core.workflow import Workflow
from buildbananas.services.jobs import JobControlError, cancel_job
from buildbananas.services.linear import (
    LinearError,
    add_comment,
    approve,
    create_issue,
    fetch_comments,
    fetch_issues,
    reject,
    set_status,
)
from buildbananas.services.worktree import WorktreeError, check_handoff
from buildbananas.state.cache import Cache
from buildbananas.state.files import WriteError
from buildbananas.state.store import Store

Work = Callable[[], Coroutine[Any, Any, None]]
# Runs `work` in the background, in `group`; when `exclusive`, it cancels the
# group's work still running.
Spawn = Callable[[Work, str, bool], None]

VERIFIED_CHANGED = (
    "The worktree of {identifier} changed since it was verified: send it back to "
    "build with x"
)
# A job gets TimeoutStopSec (60s) to stop, then a few seconds to record it.
STOP_WAIT_SECONDS = 90.0
STOP_POLL_SECONDS = 0.5


class TaskService:
    def __init__(
        self,
        api_key: str,
        workflow: Workflow,
        repo: str | None,
        store: Store,
        cache: Cache,
        jobs_root: Path,
        spawn: Spawn,
        poll_jobs: Callable[[], None],
    ) -> None:
        self.api_key = api_key
        self.workflow = workflow
        self.repo = repo
        self.store = store
        self.cache = cache
        self.jobs_root = jobs_root
        self.spawn = spawn
        # Asks for the jobs to be read again soon.
        self.poll_jobs = poll_jobs
        # Jobs asked to stop, so a poll does not stop them again.
        self.stopping: set[str] = set()
        # Tasks a run or a close is taking through its steps.
        self.finishing: set[str] = set()
        self.write_warned = False

    def refresh(self) -> None:
        self.spawn(self.load_issues, "issues", True)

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
        self.spawn(partial(self.load_cached_comments, issues), "cache", False)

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
            True,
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

    async def create(self, title: str) -> str:
        """Returns the new task's identifier, once the board has it."""
        identifier = await create_issue(self.api_key, self.workflow, title)
        await self.load_issues()
        return identifier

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
