import json
import re
import time
from pathlib import Path

import pytest
from conftest import DISCUSSION, SAMPLE

from buildbananas.state.cache import VERSION, Cache
from buildbananas.state.files import WriteError, project_folder
from buildbananas.state.store import Sync
from buildbananas.ui.widgets.status_line import sync_label


@pytest.fixture
def cache(tmp_path: Path) -> Cache:
    return Cache(project_folder(tmp_path / "cache", "Agent Workflow Harness", None))


def test_project_folder_is_a_slug_and_a_repo(tmp_path: Path) -> None:
    name = project_folder(tmp_path, "Agent Workflow Harness", "/work/a").name
    assert re.fullmatch(r"agent-workflow-harness-[0-9a-f]{8}", name)
    assert project_folder(tmp_path, "../..", None).name.startswith("project-")


def test_two_repos_on_one_project_get_their_own_folders(tmp_path: Path) -> None:
    first = project_folder(tmp_path, "Same", "/work/a")
    assert first != project_folder(tmp_path, "Same", "/work/b")
    assert first == project_folder(tmp_path, "Same", "/work/a")


def test_issues_round_trip(cache: Cache) -> None:
    assert cache.load_issues() is None
    cache.save_issues(SAMPLE, 123.5)
    assert cache.load_issues() == (SAMPLE, 123.5)


def test_comments_round_trip(cache: Cache) -> None:
    assert cache.load_comments("PRE-336") is None
    cache.save_comments("PRE-336", DISCUSSION["PRE-336"])
    assert cache.load_comments("PRE-336") == DISCUSSION["PRE-336"]


def test_folders_are_private_and_no_temp_files_stay(cache: Cache) -> None:
    cache.save_issues(SAMPLE, 1.0)
    cache.save_comments("PRE-336", [])
    for folder in (cache.folder.parent, cache.folder, cache.folder / "comments"):
        assert folder.stat().st_mode & 0o777 == 0o700
    assert not list(cache.folder.rglob("*.tmp"))


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        json.dumps({"version": VERSION + 1, "saved_at": 1.0, "issues": []}),
        json.dumps({"version": VERSION, "issues": []}),
        json.dumps({"version": VERSION, "saved_at": 1.0, "issues": [{"x": 1}]}),
    ],
)
def test_unreadable_issues_read_as_nothing(cache: Cache, content: str) -> None:
    cache.folder.mkdir(parents=True)
    (cache.folder / "issues.json").write_text(content, encoding="utf-8")
    assert cache.load_issues() is None


def test_unreadable_comments_read_as_nothing(cache: Cache) -> None:
    folder = cache.folder / "comments"
    folder.mkdir(parents=True)
    (folder / "PRE-1.json").write_text('{"version": 1, "comments": [1]}')
    assert cache.load_comments("PRE-1") is None


def test_unsafe_identifiers_are_never_paths(cache: Cache) -> None:
    cache.save_comments("../escape", DISCUSSION["PRE-336"])
    assert cache.load_comments("../escape") is None
    assert not cache.folder.parent.exists()


def test_write_failure_is_a_cache_error(tmp_path: Path) -> None:
    blocker = tmp_path / "cache"
    blocker.write_text("a file where the folder should be")
    with pytest.raises(WriteError):
        Cache(project_folder(blocker, "p", None)).save_issues(SAMPLE, 1.0)


def test_sync_label() -> None:
    now = time.time()
    assert sync_label(Sync(), now) == ""
    assert sync_label(Sync(refreshing=True), now) == "↻ refreshing"
    assert sync_label(Sync("live", now - 30), now) == "synced just now"
    assert sync_label(Sync("live", now - 300), now) == "synced 5m ago"
    assert sync_label(Sync("live", now - 7200), now) == "synced 2h ago"
    assert sync_label(Sync("live", now, refreshing=True), now) == "↻ refreshing"
    offline = sync_label(Sync("live", now - 300, error="offline"), now)
    assert offline == "synced 5m ago · offline"
    cached = sync_label(Sync("cached", now, refreshing=True), now)
    assert (
        cached == f"cached {time.strftime('%H:%M', time.localtime(now))} · ↻ refreshing"
    )
    older = sync_label(Sync("cached", now - 3 * 86400), now)
    assert older.startswith("cached ") and len(older.split()) == 4
