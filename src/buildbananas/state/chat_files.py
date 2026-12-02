"""The Claude session behind each chat, so closing and reopening `c` or `C` continues it.

One file per task and stage under `chats/`, and one per project for the console.
The stage session a task chat was forked from is kept, so a newer stage run starts
a new chat instead of continuing a stale one.
"""

from dataclasses import dataclass
from pathlib import Path

from buildbananas.state.cache import SAFE_NAME
from buildbananas.state.files import WriteError, read_json, slug, write_json

VERSION = 1


@dataclass(frozen=True)
class ChatRecord:
    session_id: str
    # None for a chat that started fresh, with no stage session to fork.
    forked_from: str | None
    # The session's running cost estimate at its last turn: a resumed session's
    # totals start from here, so this chat's own spend is measured against it.
    total_usd: float
    # What this chat itself has spent, over every time it was opened.
    spent_usd: float


def chats_folder(root: Path) -> Path:
    return root / "chats"


def chat_path(root: Path, identifier: str, stage: str) -> Path:
    name = f"{identifier}-{stage}"
    if not SAFE_NAME.fullmatch(name):
        raise ValueError(f"Not an issue identifier and stage: {name!r}")
    return chats_folder(root) / f"{name}.json"


def console_path(root: Path, project: str) -> Path:
    return chats_folder(root) / f"console-{slug(project)}.json"


def load_chat(root: Path, identifier: str, stage: str) -> ChatRecord | None:
    return load_record(chat_path(root, identifier, stage))


def save_chat(root: Path, identifier: str, stage: str, record: ChatRecord) -> None:
    save_record(root, chat_path(root, identifier, stage), record)


def load_record(path: Path) -> ChatRecord | None:
    data = read_json(path, VERSION)
    session_id = data.get("session_id")
    forked_from = data.get("forked_from")
    total = data.get("total_usd")
    # Records written before `spent_usd` existed: a chat that started fresh
    # spent its whole total; a forked one's own share is unknown.
    spent = data.get("spent_usd", total if forked_from is None else 0.0)
    if (
        not isinstance(session_id, str)
        or not session_id
        or not (forked_from is None or isinstance(forked_from, str))
        or not _is_amount(total)
        or not _is_amount(spent)
    ):
        return None
    return ChatRecord(session_id, forked_from, float(total), float(spent))


def _is_amount(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def save_record(root: Path, path: Path, record: ChatRecord) -> None:
    write_json(
        chats_folder(root),
        path,
        VERSION,
        {
            "session_id": record.session_id,
            "forked_from": record.forked_from,
            "total_usd": record.total_usd,
            "spent_usd": record.spent_usd,
        },
    )


def forget_record(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        raise WriteError(f"Could not remove {path}: {error}") from error
