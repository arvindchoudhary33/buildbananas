"""One folder per job, written by the detached job and polled by the TUI.

`state.json` is a snapshot replaced atomically, `events.jsonl` the condensed
stream events, `job.log` what went wrong and the final result.
"""

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from buildbananas.state.cache import SAFE_NAME
from buildbananas.state.files import write_json, xdg_folder

VERSION = 1
STATE_FILE = "state.json"
EVENTS_FILE = "events.jsonl"
LOG_FILE = "job.log"

JobStatus = Literal["queued", "running", "done", "failed"]


@dataclass
class JobState:
    identifier: str
    stage: str
    state: JobStatus
    pid: int
    started_at: float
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
