import os
from pathlib import Path

from buildbananas.state.chat_files import (
    ChatRecord,
    chat_path,
    chats_folder,
    console_path,
    console_saved_at,
    save_chat,
    save_record,
    saved_chats,
)


def test_saved_chats_are_the_task_chats_with_a_session_newest_first(
    tmp_path: Path,
) -> None:
    save_chat(tmp_path, "PRE-1", "design", ChatRecord("one", None, 1.0, 0.5))
    save_chat(tmp_path, "PRE-2", "build", ChatRecord("two", "stage", 2.0, 1.5))
    folder = chats_folder(tmp_path)
    first = chat_path(tmp_path, "PRE-1", "design")
    later = first.stat().st_mtime + 10
    os.utime(first, (later, later))
    save_record(tmp_path, console_path(tmp_path, "p"), ChatRecord("c", None, 0, 0))
    (folder / "PRE-3-design.json").write_text("not json")
    (folder / "notes.txt").write_text("x")

    saved = saved_chats(tmp_path)

    assert [(c.identifier, c.stage) for c in saved] == [
        ("PRE-1", "design"),
        ("PRE-2", "build"),
    ]
    assert saved[0].spent_usd == 0.5


def test_no_chats_folder_means_no_saved_chats(tmp_path: Path) -> None:
    assert saved_chats(tmp_path / "missing") == []


def test_a_console_is_saved_once_it_has_been_used(tmp_path: Path) -> None:
    assert console_saved_at(tmp_path, "Project") is None
    save_record(
        tmp_path, console_path(tmp_path, "Project"), ChatRecord("c", None, 0, 0)
    )
    assert console_saved_at(tmp_path, "Project") is not None
