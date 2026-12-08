"""Start, read and stop detached jobs. The TUI never owns them.

Each job is the systemd user unit `bb-<ID>` running `python -m buildbananas.job`,
which writes its progress to the job folder (`state/job_files.py`).
"""

import asyncio
import os
import sys
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from buildbananas.core.jobs import DIED, Activity, Job, activity, classify
from buildbananas.core.models import Issue
from buildbananas.state.files import WriteError
from buildbananas.state.job_files import (
    CANCEL_FILE,
    STATE_FILE,
    events_stamp,
    job_folder,
    load_event_tail,
    load_state,
    load_states,
    save_state,
)

UNIT_PREFIX = "bb-"
# Units do not inherit the shell environment, and the user manager's PATH has no
# `claude`. A bare `--setenv=NAME` copies the value without putting it in argv; an
# unset name would arrive as an empty string, so only set names are passed.
PASSED_ENV = (
    "LINEAR_API_KEY",
    "BUILDBANANAS_MAX_AGENTS",
    "BUILDBANANAS_STALL_MINUTES",
    "XDG_STATE_HOME",
    "PATH",
)
DEAD_UNIT_STATES = ("inactive", "failed")


class JobControlError(Exception):
    pass


def unit_name(identifier: str) -> str:
    return f"{UNIT_PREFIX}{identifier}.service"


async def start_job(
    root: Path, repo: str, issue: Issue, env: Mapping[str, str] = os.environ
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
        # Found from the git root, so it may be in no environment.
        f"--setenv=BUILDBANANAS_REPO={repo}",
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
    jobs = {
        identifier: classify(state, alive.get(identifier, False), now, stall_minutes)
        for identifier, state in states.items()
    }
    for identifier, job in jobs.items():
        # A job that ended well has nothing left to show; the others show what they did last.
        if job.status != "done":
            calls = await asyncio.to_thread(_activity_of, root, identifier)
            jobs[identifier] = replace(job, activity=calls)
    return jobs


# Events files only grow while their job runs, so each is read again only when it changed.
_activity_cache: dict[
    tuple[Path, str], tuple[tuple[int, int], tuple[Activity, ...]]
] = {}


def _activity_of(root: Path, identifier: str) -> tuple[Activity, ...]:
    stamp = events_stamp(root, identifier)
    if stamp is None:
        return ()
    cached = _activity_cache.get((root, identifier))
    if cached and cached[0] == stamp:
        return cached[1]
    calls = activity(load_event_tail(root, identifier))
    _activity_cache[(root, identifier)] = (stamp, calls)
    return calls


async def settle_death(root: Path, job: Job) -> Job:
    """Write a dead job's ending to its state file, so it is recorded only once."""
    state = replace(job.state, state="failed", error=DIED, finished_at=time.time())
    try:
        await asyncio.to_thread(save_state, root, state)
    except WriteError as error:
        raise JobControlError(str(error)) from error
    return replace(job, state=state)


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
