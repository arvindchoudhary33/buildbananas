"""One folder per job, written by the detached job and polled by the TUI.

`state.json` is a snapshot replaced atomically, `events.jsonl` the condensed
stream events, `job.log` what went wrong and the final result. The TUI writes
`cancel` with the reason just before it stops a job, and `notified.json` once it
has told the user how the job ended.
"""

from dataclasses import asdict, fields
from pathlib import Path

from buildbananas.core.jobs import JobState
from buildbananas.state.cache import SAFE_NAME
from buildbananas.state.files import read_json, write_json, xdg_folder

VERSION = 1
STATE_FILE = "state.json"
EVENTS_FILE = "events.jsonl"
LOG_FILE = "job.log"
CANCEL_FILE = "cancel"
NOTIFIED_FILE = "notified.json"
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
