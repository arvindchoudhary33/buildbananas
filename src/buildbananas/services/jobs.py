"""Start, read and stop detached jobs. The TUI never owns them.

Each job is the systemd user unit `bb-<ID>` running `python -m buildbananas.job`,
which writes its progress to the job folder (`state/job_files.py`).
"""

import asyncio
import os
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from buildbananas.core.models import Issue
from buildbananas.state.job_files import (
    CANCEL_FILE,
    STATE_FILE,
    JobState,
    job_folder,
    load_state,
    load_states,
)

UNIT_PREFIX = "bb-"
# Units do not inherit the shell environment, and the user manager's PATH has no
# `claude`. A bare `--setenv=NAME` copies the value without putting it in argv; an
# unset name would arrive as an empty string, so only set names are passed.
PASSED_ENV = (
    "LINEAR_API_KEY",
    "BUILDBANANAS_REPO",
    "BUILDBANANAS_PROJECT",
    "BUILDBANANAS_MAX_AGENTS",
    "BUILDBANANAS_STALL_MINUTES",
    "XDG_STATE_HOME",
    "PATH",
)
DEAD_UNIT_STATES = ("inactive", "failed")
# The job writes a heartbeat every 10 s.
HEARTBEAT_STALE_SECONDS = 60

JobStatus = Literal["queued", "running", "stalled", "done", "failed"]


class JobControlError(Exception):
    pass


@dataclass(frozen=True)
class Job:
    state: JobState
    status: JobStatus
    error: str | None = None
    quiet_seconds: float | None = None

    @property
    def active(self) -> bool:
        return self.status in ("queued", "running", "stalled")


def unit_name(identifier: str) -> str:
    return f"{UNIT_PREFIX}{identifier}.service"


async def start_job(
    root: Path, issue: Issue, env: Mapping[str, str] = os.environ
) -> str | None:
    """Start the unit and return a warning to show, if any."""
    folder = job_folder(root, issue.identifier)
    if (await _units_alive([issue.identifier]))[issue.identifier]:
        raise JobControlError(f"{issue.identifier} already has a job running")
    # Until the new job writes its own, an old state would show as this job's.
    (folder / STATE_FILE).unlink(missing_ok=True)
    code, _, errors = await _run(
        "systemd-run",
        "--user",
        f"--unit={unit_name(issue.identifier)}",
        "--collect",
        "--same-dir",
        "--property=Type=exec",
        # SIGTERM reaches job.py only, which stops claude with SIGINT so the
        # cost still arrives; the rest is killed after it exits.
        "--property=KillMode=mixed",
        "--property=TimeoutStopSec=60",
        *(f"--setenv={name}" for name in PASSED_ENV if name in env),
        sys.executable,
        "-m",
        "buildbananas.job",
        issue.identifier,
        issue.stage,
        env=env,
    )
    if code != 0:
        raise JobControlError(
            f"Could not start {issue.identifier}: {errors.strip() or f'exit {code}'}"
        )
    return await _linger_warning()


async def cancel_job(root: Path, identifier: str, reason: str = "cancelled") -> None:
    folder = job_folder(root, identifier)
    await asyncio.to_thread(_write_reason, folder, reason)
    code, _, errors = await _run(
        "systemctl", "--user", "stop", "--no-block", unit_name(identifier)
    )
    if code != 0:
        raise JobControlError(
            f"Could not stop {identifier}: {errors.strip() or f'exit {code}'}"
        )


async def read_jobs(root: Path, stall_minutes: int) -> dict[str, Job]:
    states = await asyncio.to_thread(load_states, root)
    unfinished = [i for i, s in states.items() if s.state in ("queued", "running")]
    alive = await _units_alive(unfinished)
    # A job can finish between reading its state and asking systemd, so a unit
    # that is gone gets its state read again before it counts as died.
    for identifier in unfinished:
        if not alive[identifier]:
            state = await asyncio.to_thread(load_state, root, identifier)
            if state:
                states[identifier] = state
    now = time.time()
    return {
        identifier: classify(state, alive.get(identifier, False), now, stall_minutes)
        for identifier, state in states.items()
    }


def classify(state: JobState, alive: bool, now: float, stall_minutes: int) -> Job:
    if state.state == "done":
        return Job(state, "done")
    if state.state == "failed":
        return Job(state, "failed", state.error)
    if not alive:
        return Job(state, "failed", "died")
    if state.state == "queued":
        return Job(state, "queued")
    quiet = now - (state.last_output_at or state.running_at or state.started_at)
    heartbeat_age = now - (state.heartbeat_at or state.started_at)
    if quiet > stall_minutes * 60 or heartbeat_age > HEARTBEAT_STALE_SECONDS:
        return Job(state, "stalled", quiet_seconds=quiet)
    return Job(state, "running")


def superseded(job: Job, issue: Issue | None) -> str | None:
    """Why a job that is still going should stop, now that Linear has moved on."""
    # A missing issue may only be outside the fetched page, so it is left alone.
    if not job.active or issue is None:
        return None
    if issue.closed:
        return f"superseded: {issue.identifier} is {issue.status}"
    if issue.stage != job.state.stage:
        return f"superseded: stage is now {issue.stage}"
    return None


async def _units_alive(identifiers: list[str]) -> dict[str, bool]:
    if not identifiers:
        return {}
    # One state per line, in order; a unit that is gone reads as inactive.
    _, output, errors = await _run(
        "systemctl", "--user", "is-active", *map(unit_name, identifiers)
    )
    states = output.split()
    if len(states) != len(identifiers):
        raise JobControlError(f"Could not ask systemd about jobs: {errors.strip()}")
    return {
        identifier: state not in DEAD_UNIT_STATES
        for identifier, state in zip(identifiers, states, strict=True)
    }


async def _linger_warning() -> str | None:
    code, output, _ = await _run(
        "loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"
    )
    if code != 0:
        return "Could not check lingering: jobs may stop when you log out"
    if output.strip() != "yes":
        return (
            "Lingering is off: jobs stop when you log out "
            "(loginctl enable-linger to keep them)"
        )
    return None


def _write_reason(folder: Path, reason: str) -> None:
    try:
        (folder / CANCEL_FILE).write_text(reason, encoding="utf-8")
    except OSError as error:
        raise JobControlError(
            f"Could not write {folder / CANCEL_FILE}: {error}"
        ) from error


async def _run(
    *args: str, env: Mapping[str, str] | None = None
) -> tuple[int, str, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise JobControlError(f"Could not run {args[0]}: {error}") from error
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        process.kill()
        await process.wait()
        raise
    assert process.returncode is not None
    return (
        process.returncode,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )
