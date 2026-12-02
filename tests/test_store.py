from conftest import SAMPLE, issue

from buildbananas.core.models import Comment
from buildbananas.state.store import (
    CommentsChanged,
    Event,
    IssuesChanged,
    JobChanged,
    SelectionChanged,
    Store,
    SyncChanged,
)

COMMENT = Comment("arvind", "Looks good", "2026-12-01T10:00:00Z")


def recording(store: Store) -> list[Event]:
    events: list[Event] = []
    store.subscribe(events.append)
    return events


def test_set_issues_reports_only_what_changed() -> None:
    store = Store()
    store.set_issues(SAMPLE, "live", 1.0)
    events = recording(store)
    edited = issue(364, "Session token guard, renamed", "design")
    store.set_issues([*SAMPLE[:2], edited, *SAMPLE[3:7]], "live", 2.0)
    assert events == [
        IssuesChanged(frozenset({"PRE-364"}), frozenset({"PRE-390"})),
        SyncChanged(),
    ]
    assert store.issues["PRE-364"] == edited


def test_identical_issues_send_no_change() -> None:
    store = Store()
    store.set_issues(SAMPLE, "cached", 1.0)
    events = recording(store)
    store.set_issues(list(SAMPLE), "live", 2.0)
    assert events == [SyncChanged()]
    assert store.sync.source == "live"
    assert store.sync.fetched_at == 2.0


def test_refresh_state() -> None:
    store = Store()
    events = recording(store)
    store.start_refresh()
    store.set_issues(SAMPLE, "live", 1.0)
    assert store.sync.refreshing
    store.end_refresh("offline")
    assert not store.sync.refreshing
    assert store.sync.error == "offline"
    store.end_refresh("offline")
    assert events.count(SyncChanged()) == 3
    store.start_refresh()
    store.set_issues(SAMPLE, "live", 2.0)
    assert store.sync.error is None


def test_jobs() -> None:
    store = Store()
    events = recording(store)
    store.set_job("PRE-1", "queued")
    store.set_job("PRE-1", "queued")
    store.set_job("PRE-1", None)
    store.set_job("PRE-1", None)
    assert events == [JobChanged("PRE-1"), JobChanged("PRE-1")]
    assert store.jobs == {}


def test_comments_and_priming() -> None:
    store = Store()
    events = recording(store)
    store.set_comments("PRE-1", [COMMENT])
    store.set_comments("PRE-1", [COMMENT])
    store.prime_comments("PRE-1", [])
    assert store.comments["PRE-1"] == (COMMENT,)
    store.prime_comments("PRE-2", [COMMENT])
    assert events == [CommentsChanged("PRE-1"), CommentsChanged("PRE-2")]


def test_selection() -> None:
    store = Store()
    store.set_issues(SAMPLE, "live", 1.0)
    events = recording(store)
    store.select("PRE-336")
    store.select("PRE-336")
    assert store.selected_issue == SAMPLE[0]
    store.select("stage:design")
    assert store.selected_issue is None
    assert events == [SelectionChanged("PRE-336"), SelectionChanged("stage:design")]


def test_unsubscribe() -> None:
    store = Store()
    events: list[Event] = []
    unsubscribe = store.subscribe(events.append)
    unsubscribe()
    store.select("PRE-1")
    assert events == []
