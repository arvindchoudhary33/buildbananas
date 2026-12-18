"""One folder per job, written by the detached job and polled by the TUI.

`state.json` is a snapshot replaced atomically, `events.jsonl` the condensed
stream events, `job.log` what went wrong and the final result. The TUI writes
`cancel` with the reason just before it stops a job, `notified.json` once it
has told the user how the job ended, and appends to `inbox.jsonl` the messages
the user sends a running job.
"""

import json
import os
import uuid
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

from buildbananas.core.jobs import JobState, Steer
from buildbananas.state.cache import SAFE_NAME
from buildbananas.state.files import WriteError, read_json, write_json, xdg_folder

VERSION = 1
STATE_FILE = "state.json"
EVENTS_FILE = "events.jsonl"
LOG_FILE = "job.log"
CANCEL_FILE = "cancel"
NOTIFIED_FILE = "notified.json"
INBOX_FILE = "inbox.jsonl"
# Enough of the end of events.jsonl for the last few tool calls.
EVENTS_TAIL_BYTES = 64 * 1024


def default_root() -> Path:
    return xdg_folder("XDG_STATE_HOME", ".local/state")


def jobs_folder(root: Path) -> Path:
    return root / "jobs"


def job_folder(root: Path, identifier: str) -> Path:
    if not SAFE_NAME.fullmatch(identifier):
        raise ValueError(f"Not an issue identifier: {identifier!r}")
    return jobs_folder(root) / identifier


def slots_folder(root: Path) -> Path:
    return root / "slots"


def save_state(root: Path, state: JobState) -> None:
    path = job_folder(root, state.identifier) / STATE_FILE
    write_json(jobs_folder(root), path, VERSION, asdict(state))


def load_state(root: Path, identifier: str) -> JobState | None:
    data = read_json(job_folder(root, identifier) / STATE_FILE, VERSION)
    names = {f.name for f in fields(JobState)}
    try:
        state = JobState(**{k: v for k, v in data.items() if k in names})
    except TypeError:
        return None
    return state if state.identifier == identifier else None


def load_states(root: Path) -> dict[str, JobState]:
    try:
        folders = list(jobs_folder(root).iterdir())
    except OSError:
        return {}
    states = {}
    for folder in folders:
        if SAFE_NAME.fullmatch(folder.name):
            state = load_state(root, folder.name)
            if state:
                states[folder.name] = state
    return states


def events_stamp(root: Path, identifier: str) -> tuple[int, int] | None:
    """Size and change time of `events.jsonl`, which differ once it has new events."""
    try:
        info = (job_folder(root, identifier) / EVENTS_FILE).stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def load_event_tail(root: Path, identifier: str) -> list[str]:
    """The last whole lines of `events.jsonl`; none when it cannot be read."""
    try:
        with open(job_folder(root, identifier) / EVENTS_FILE, "rb") as events:
            size = events.seek(0, 2)
            events.seek(max(0, size - EVENTS_TAIL_BYTES))
            data = events.read()
    except OSError:
        return []
    lines = data.decode(errors="replace").splitlines()
    # A cut-off first line is half an event.
    return lines[1:] if size > EVENTS_TAIL_BYTES else lines


def load_notified(root: Path, identifier: str) -> float | None:
    """When the job that the user was last told about finished."""
    value = read_json(job_folder(root, identifier) / NOTIFIED_FILE, VERSION).get(
        "finished_at"
    )
    return value if isinstance(value, float | int) else None


def save_notified(root: Path, identifier: str, finished_at: float) -> None:
    path = job_folder(root, identifier) / NOTIFIED_FILE
    write_json(jobs_folder(root), path, VERSION, {"finished_at": finished_at})


def append_steer(root: Path, identifier: str, steer: Steer) -> None:
    """One whole line in one append, so the job never reads half a message."""
    line = json.dumps({"id": steer.id, "text": steer.text}) + "\n"
    path = job_folder(root, identifier) / INBOX_FILE
    try:
        descriptor = os.open(
            path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600
        )
        try:
            os.write(descriptor, line.encode())
        finally:
            os.close(descriptor)
    except OSError as error:
        raise WriteError(f"Could not send to {identifier}: {error}") from error


def read_steers(root: Path, identifier: str, offset: int) -> tuple[list[Steer], int]:
    """The whole messages after `offset`, and the offset to read from next."""
    lines, offset = _read_lines(job_folder(root, identifier) / INBOX_FILE, offset)
    return [steer for line in lines if (steer := _steer(line))], offset


def read_events(
    root: Path, identifier: str, offset: int
) -> tuple[list[dict[str, Any]], int]:
    """The whole events after `offset`, and the offset to read from next."""
    lines, offset = _read_lines(job_folder(root, identifier) / EVENTS_FILE, offset)
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events, offset


def read_log(
    root: Path, identifier: str, offset: int
) -> tuple[list[dict[str, Any]], int, bool]:
    """The events after `offset`, the offset to read from next, and whether the
    log started over: a file smaller than `offset` is a new run's."""
    stamp = events_stamp(root, identifier)
    restart = offset == 0 or (stamp is not None and stamp[0] < offset)
    events, offset = read_events(root, identifier, 0 if restart else offset)
    return events, offset, restart


def _read_lines(path: Path, offset: int) -> tuple[list[bytes], int]:
    # A line still being written waits for the next read.
    try:
        with open(path, "rb") as source:
            source.seek(offset)
            data = source.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n") + 1
    return data[:end].splitlines(), offset + end


def _steer(line: bytes) -> Steer | None:
    try:
        data = json.loads(line)
        uuid.UUID(data["id"])
        text = data["text"]
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    return Steer(data["id"], text)
