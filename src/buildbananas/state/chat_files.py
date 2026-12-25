"""The Claude session behind each chat, so closing and reopening `c` or `C` continues it.

One file per task and stage under `chats/`, and one per project for the console.
The stage session a task chat was forked from is kept, so a newer stage run starts
a new chat instead of continuing a stale one.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from buildbananas.state.cache import SAFE_NAME
from buildbananas.state.files import WriteError, read_json, slug, write_json

CHAT_FILE = re.compile(r"(?P<identifier>[A-Za-z0-9]+-\d+)-(?P<stage>[a-z]+)\.json")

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


@dataclass(frozen=True)
class SavedChat:
    identifier: str
    stage: str
    spent_usd: float
    # When its session was last saved: the last time the chat was used.
    updated_at: float


def saved_chats(root: Path) -> list[SavedChat]:
    """Every task chat with a saved session, most recently used first."""
    try:
        files = list(chats_folder(root).iterdir())
    except OSError:
        return []
    saved = []
    for path in files:
        named = CHAT_FILE.fullmatch(path.name)
        record = load_record(path) if named else None
        if not named or not record:
            continue
        try:
            updated_at = path.stat().st_mtime
        except OSError:
            continue
        saved.append(
            SavedChat(named["identifier"], named["stage"], record.spent_usd, updated_at)
        )
    return sorted(saved, key=lambda chat: chat.updated_at, reverse=True)


def console_saved_at(root: Path, project: str) -> float | None:
    """When the project's console was last used; None if it never was."""
    path = console_path(root, project)
    if load_record(path) is None:
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def forget_record(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        raise WriteError(f"Could not remove {path}: {error}") from error
