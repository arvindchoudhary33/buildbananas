"""One folder per job, written by the detached job and polled by the TUI.

`state.json` is a snapshot replaced atomically, `events.jsonl` the condensed
stream events, `job.log` what went wrong and the final result. The TUI writes
`cancel` with the reason just before it stops a job.
"""

from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Literal

from buildbananas.state.cache import SAFE_NAME
from buildbananas.state.files import read_json, write_json, xdg_folder

VERSION = 1
STATE_FILE = "state.json"
EVENTS_FILE = "events.jsonl"
LOG_FILE = "job.log"
CANCEL_FILE = "cancel"

JobStatus = Literal["queued", "running", "done", "failed"]


@dataclass
class JobState:
    identifier: str
    stage: str
    state: JobStatus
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
    output_tokens: int | None = None
    cost_usd: float | None = None
    session_id: str | None = None
    error: str | None = None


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
