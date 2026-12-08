"""`python -m buildbananas.job <ID> <stage>`: run one stage outside the TUI.

systemd runs it as the unit `bb-<ID>`, so the agent outlives the TUI. Everything
it knows goes to the job folder (`state/job_files.py`), which the TUI polls.
"""

import asyncio
import fcntl
import json
import os
import signal
import sys
import time
import traceback
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from buildbananas.core.jobs import JobState, Steer, stop_note
from buildbananas.core.models import STAGES, Comment, Issue
from buildbananas.core.settings import SettingsError, read_settings
from buildbananas.core.stream import Progress
from buildbananas.core.workflow import ConfigError, Workflow
from buildbananas.services.config import read_workflow
from buildbananas.services.linear import (
    LinearError,
    close_client,
    fetch_comments,
    fetch_issue,
    record_stop,
)
from buildbananas.services.runner import AgentError, AgentResult
from buildbananas.services.stages import run_stage
from buildbananas.services.worktree import NoChangesError, WorktreeError
from buildbananas.state.cache import SAFE_NAME
from buildbananas.state.job_files import (
    CANCEL_FILE,
    EVENTS_FILE,
    INBOX_FILE,
    LOG_FILE,
    default_root,
    job_folder,
    read_steers,
    save_state,
    slots_folder,
)

HEARTBEAT_SECONDS = 10
SLOT_POLL_SECONDS = 1
RECORD_SECONDS = 20
INBOX_POLL_SECONDS = 1


class JobError(Exception):
    pass


class Job:
    def __init__(self, root: Path, identifier: str, stage: str) -> None:
        self.root = root
        self.stage = stage
        self.state = JobState(
            identifier=identifier,
            stage=stage,
            state="queued",
            pid=os.getpid(),
            started_at=time.time(),
        )
        self.slot: int | None = None
        self.cancelled = False
        # The defaults until the repo's config is read, so a stop is still recorded.
        self.workflow = Workflow()
        # What the stages before the current one cost, when the job runs several.
        self.spent_usd = 0.0
        # Shared by every stage's inbox, so no stage is sent a message twice.
        self.inbox_offset = 0
        folder = job_folder(root, identifier)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Before the state is saved: once the TUI sees this job it may send to it,
        # and reads its events as this run's.
        (folder / INBOX_FILE).unlink(missing_ok=True)
        self.events: TextIO = open(folder / EVENTS_FILE, "w", encoding="utf-8")  # noqa: SIM115
        self.save()
        (folder / CANCEL_FILE).unlink(missing_ok=True)
        self.log: TextIO = open(folder / LOG_FILE, "w", encoding="utf-8")  # noqa: SIM115
        self.write_log(f"queued {identifier} {stage}")
        self.write_event({"type": "stage", "stage": stage})

    async def run(self) -> bool:
        task = asyncio.current_task()
        assert task
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, self.cancel, task)
        heartbeat = asyncio.create_task(self.heartbeat())
        try:
            # Before the first await, so a stop recorded on cancel uses its names.
            self.workflow = read_workflow(os.environ.get("BUILDBANANAS_REPO"))
            result = await self.run_stage()
        except asyncio.CancelledError:
            # Handled: the Linear calls below must not be cancelled again.
            task.uncancel()
            reason = self.cancel_reason()
            self.fail(reason)
            await self.record_stop(reason)
            return False
        except NoChangesError as error:
            self.fail(str(error), error.summary)
            return False
        except (
            SettingsError,
            ConfigError,
            JobError,
            LinearError,
            AgentError,
            WorktreeError,
        ) as error:
            self.fail(str(error))
            return False
        except Exception as error:
            self.write_log(traceback.format_exc())
            self.fail(f"crashed: {type(error).__name__}: {error}")
            return False
        else:
            self.finish(result)
            return True
        finally:
            for signum in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(signum)
            heartbeat.cancel()
            if self.slot is not None:
                os.close(self.slot)
            await close_client()
            self.events.close()
            self.log.close()

    async def run_stage(self) -> AgentResult:
        settings = read_settings(os.environ)
        if not settings.repo:
            raise JobError("BUILDBANANAS_REPO is not set")
        await self.take_slot(settings.max_agents)
        self.state.state = "running"
        self.state.running_at = time.time()
        self.save()
        self.write_log("running")

        issue = await fetch_issue(settings.api_key, self.state.identifier)
        if issue.stage != self.stage:
            raise JobError(
                f"{issue.identifier} is at stage {issue.stage}, not {self.stage}"
            )

        async def load_comments(issue: Issue) -> list[Comment]:
            return await fetch_comments(settings.api_key, issue)

        return await run_stage(
            settings.api_key,
            self.workflow,
            settings.repo,
            issue,
            load_comments,
            self.on_event,
            self.inbox,
            self.next_stage,
        )

    def next_stage(self, stage: str) -> None:
        # Saved before Linear moves the task, so the TUI sees the job at the new
        # stage first. The cost so far already counts every stage before.
        self.spent_usd = self.state.cost_usd or self.spent_usd
        self.stage = stage
        self.state.stage = stage
        self.save()
        self.write_log(f"running {stage}")
        self.write_event({"type": "stage", "stage": stage})

    async def inbox(self) -> AsyncIterator[Steer]:
        while True:
            steers, self.inbox_offset = await asyncio.to_thread(
                read_steers, self.root, self.state.identifier, self.inbox_offset
            )
            for steer in steers:
                self.write_log(f"message from the user: {steer.text}")
                yield steer
            await asyncio.sleep(INBOX_POLL_SECONDS)

    async def take_slot(self, max_agents: int) -> None:
        folder = slots_folder(self.root)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The kernel drops a flock when its process dies, so a crash never leaks a slot.
        while True:
            for number in range(max_agents):
                descriptor = os.open(
                    folder / f"{number}.lock",
                    os.O_RDWR | os.O_CREAT | os.O_CLOEXEC,
                    0o600,
                )
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(descriptor)
                else:
                    self.slot = descriptor
                    return
            await asyncio.sleep(SLOT_POLL_SECONDS)

    def write_event(self, event: dict[str, Any]) -> float:
        now = time.time()
        self.events.write(json.dumps({"at": now, **event}) + "\n")
        self.events.flush()
        return now

    def on_event(self, progress: Progress, event: dict[str, Any]) -> None:
        now = self.write_event(event)
        state = self.state
        state.last_output_at = now
        state.phase = progress.phase
        state.last_tool = progress.last_tool
        state.tool_calls = progress.tool_calls
        state.turns = progress.turns
        state.input_tokens = progress.input_tokens
        state.cache_read_tokens = progress.cache_read_tokens
        state.cache_creation_tokens = progress.cache_creation_tokens
        state.context_tokens = progress.context_tokens
        state.output_tokens = progress.output_tokens
        if progress.cost_usd is not None:
            state.cost_usd = self.spent_usd + progress.cost_usd
        state.session_id = progress.session_id
        self.save()

    async def heartbeat(self) -> None:
        while True:
            self.state.heartbeat_at = time.time()
            self.save()
            await asyncio.sleep(HEARTBEAT_SECONDS)

    def cancel(self, task: asyncio.Task) -> None:
        # A second signal must not cut short the wait for claude's result.
        if not self.cancelled:
            self.cancelled = True
            self.write_log("cancel requested")
            task.cancel()

    def cancel_reason(self) -> str:
        path = job_folder(self.root, self.state.identifier) / CANCEL_FILE
        try:
            return path.read_text(encoding="utf-8").strip() or "cancelled"
        except OSError:
            return "cancelled"

    async def record_stop(self, reason: str) -> None:
        try:
            # Well inside the unit's TimeoutStopSec, left after claude's result.
            async with asyncio.timeout(RECORD_SECONDS):
                await record_stop(
                    read_settings(os.environ).api_key,
                    self.workflow,
                    self.state.identifier,
                    stop_note(self.state, reason),
                )
        except TimeoutError:
            self.write_log(
                f"could not record the stop in Linear: no answer in {RECORD_SECONDS}s"
            )
        except (SettingsError, LinearError) as error:
            self.write_log(f"could not record the stop in Linear: {error}")

    def finish(self, result: AgentResult) -> None:
        self.state.state = "done"
        self.state.cost_usd = result.cost_usd
        self.state.finished_at = time.time()
        self.save()
        self.write_log(f"done (${result.cost_usd:.2f})\n\n{result.text}")

    def fail(self, error: str, text: str = "") -> None:
        self.state.state = "failed"
        self.state.error = error
        self.state.finished_at = time.time()
        self.save()
        cost = self.state.cost_usd
        self.write_log(
            f"failed: {error}"
            + (f" (${cost:.2f})" if cost is not None else "")
            + (f"\n\n{text}" if text else "")
        )

    def save(self) -> None:
        save_state(self.root, self.state)

    def write_log(self, text: str) -> None:
        stamp = datetime.now().isoformat(timespec="seconds")
        self.log.write(f"{stamp} {text}\n")
        self.log.flush()


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        sys.exit("usage: python -m buildbananas.job <ID> <stage>")
    identifier, stage = args
    if not SAFE_NAME.fullmatch(identifier):
        sys.exit(f"Not an issue identifier: {identifier!r}")
    if stage not in STAGES:
        sys.exit(f"Stage must be one of {', '.join(STAGES)}, got {stage!r}")
    job = Job(default_root(), identifier, stage)
    sys.exit(0 if asyncio.run(job.run()) else 1)


if __name__ == "__main__":
    main()
