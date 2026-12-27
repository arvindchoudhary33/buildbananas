"""What a detached job is doing, from its state file and whether its unit is alive.

Pure: the files are read in `state/job_files.py` and systemd is asked in `services/jobs.py`.
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from buildbananas.core.models import Issue, role_of
from buildbananas.core.workflow import Workflow

# The job writes a heartbeat every 10 s.
HEARTBEAT_STALE_SECONDS = 60

JobFileStatus = Literal["queued", "running", "done", "failed"]
JobStatus = Literal["queued", "running", "stalled", "done", "failed"]
WORKING: tuple[JobStatus, ...] = ("running", "stalled")
# Errors of jobs stopped on purpose: by the user, or by the TUI after Linear moved on.
STOPPED = ("cancelled", "superseded")
DIED = "died"
ACTIVITY_LIMIT = 5


@dataclass
class JobState:
    identifier: str
    stage: str
    state: JobFileStatus
    pid: int
    started_at: float
    running_at: float | None = None
    heartbeat_at: float | None = None
    last_output_at: float | None = None
    finished_at: float | None = None
    phase: str | None = None
    last_tool: str | None = None
    tool_calls: int = 0
    turns: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    context_tokens: int = 0
    output_tokens: int | None = None
    cost_usd: float | None = None
    session_id: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class Steer:
    """A message the user sent to a running job; `id` is a UUID that claude echoes back."""

    id: str
    text: str


@dataclass(frozen=True)
class Activity:
    tool: str
    summary: str
    at: float


@dataclass(frozen=True)
class Job:
    state: JobState
    status: JobStatus
    error: str | None = None
    quiet_seconds: float | None = None
    # The latest tool calls, newest first.
    activity: tuple[Activity, ...] = ()

    @property
    def active(self) -> bool:
        return self.status in ("queued", "running", "stalled")


def classify(state: JobState, alive: bool, now: float, stall_minutes: int) -> Job:
    if state.state == "done":
        return Job(state, "done")
    if state.state == "failed":
        return Job(state, "failed", state.error)
    if not alive:
        return Job(state, "failed", DIED)
    if state.state == "queued":
        return Job(state, "queued")
    quiet = now - (state.last_output_at or state.running_at or state.started_at)
    heartbeat_age = now - (state.heartbeat_at or state.started_at)
    if quiet > stall_minutes * 60 or heartbeat_age > HEARTBEAT_STALE_SECONDS:
        return Job(state, "stalled", quiet_seconds=quiet)
    return Job(state, "running")


def activity(lines: Iterable[str], limit: int = ACTIVITY_LIMIT) -> tuple[Activity, ...]:
    """The latest tool calls in `events.jsonl` lines, newest first; bad lines are skipped."""
    calls: list[Activity] = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "assistant":
            continue
        at = event.get("at")
        for block in event.get("content") or ():
            if isinstance(block, dict) and block.get("type") == "tool_use":
                calls.append(
                    Activity(
                        str(block.get("name") or "?"),
                        str(block.get("input") or ""),
                        at if isinstance(at, float | int) else 0.0,
                    )
                )
    return tuple(reversed(calls[-limit:]))


def superseded(job: Job, issue: Issue | None, workflow: Workflow) -> str | None:
    """Why a job that is still going should stop, now that Linear has moved on."""
    # A missing issue may only be outside the fetched page, so it is left alone.
    if not job.active or issue is None:
        return None
    if issue.closed:
        return f"superseded: {issue.identifier} is {issue.status}"
    if issue.stage != job.state.stage and not handing_on(
        workflow, issue.stage, job.state.stage
    ):
        return f"superseded: stage is now {issue.stage}"
    return None


def handing_on(workflow: Workflow, issue_stage: str, job_stage: str) -> bool:
    """The job is moving the task on to the stage it runs next, and Linear or the
    job's file has not caught up yet."""
    return job_stage == workflow.runs_on(
        issue_stage
    ) or issue_stage == workflow.runs_on(job_stage)


def shown(job: Job, issue: Issue) -> bool:
    """A job on the board: one still going, or a failure in the task's current stage.

    A job that was stopped on purpose is not a failure worth flagging.
    """
    if job.active:
        return True
    return (
        job.status == "failed"
        and not (job.error or "").startswith(STOPPED)
        and not issue.closed
        and issue.stage == job.state.stage
    )


def describe(job: Job, now: float) -> str:
    state = job.state
    if job.status == "queued":
        return "queued for a free agent slot"
    if job.status == "failed":
        return f"failed: {job.error}{_cost(state.cost_usd)}"
    if job.status == "done":
        return f"done{_cost(state.cost_usd)}"
    parts = [job.status, state.phase or "starting"]
    if state.last_tool:
        parts.append(f"last tool {state.last_tool}")
    parts.append(f"{state.tool_calls} tool calls")
    parts.append(duration(now - (state.running_at or state.started_at)))
    if job.status == "stalled" and job.quiet_seconds is not None:
        parts.append(f"no output for {duration(job.quiet_seconds)}")
    return " · ".join(parts)


def stop_note(state: JobState, reason: str) -> str:
    role = role_of(state.stage)
    return f"The {role} stopped without a handoff: {reason}{_cost(state.cost_usd)}"


def _cost(cost_usd: float | None) -> str:
    return f" (${cost_usd:.2f})" if cost_usd is not None else ""


def duration(seconds: float) -> str:
    minutes, rest = divmod(max(0, int(seconds)), 60)
    return f"{minutes}m{rest:02d}s" if minutes else f"{rest}s"


# Agents and your own sessions hand off here, below the auto-compact near 350k,
# so a fresh session continues before claude summarizes the old one.
HANDOFF_TOKENS = 300_000


def context_text(tokens: int) -> str:
    size = f"{tokens // 1000}k" if tokens >= 1000 else str(tokens)
    return f"{size} context"
