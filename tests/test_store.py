from conftest import SAMPLE, issue, job

from buildbananas.core.models import Comment
from buildbananas.core.workflow import Workflow
from buildbananas.state.store import (
    CommentsChanged,
    Counts,
    Event,
    Filter,
    FilterChanged,
    IssuesChanged,
    JobChanged,
    JobLog,
    LogChanged,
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
    store = Store(Workflow())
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
    store = Store(Workflow())
    store.set_issues(SAMPLE, "cached", 1.0)
    events = recording(store)
    store.set_issues(list(SAMPLE), "live", 2.0)
    assert events == [SyncChanged()]
    assert store.sync.source == "live"
    assert store.sync.fetched_at == 2.0


def test_filter_changes_are_announced_once() -> None:
    store = Store(Workflow())
    events = recording(store)
    store.set_filter(Filter("chat"))
    store.set_filter(Filter("chat"))
    store.set_filter(Filter("chat", "build"))
    assert events == [FilterChanged(), FilterChanged()]
    assert store.filter == Filter("chat", "build")
    assert store.filter.active
    assert not Filter("  ").active


def test_refresh_state() -> None:
    store = Store(Workflow())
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
    store = Store(Workflow())
    store.set_issues(SAMPLE, "live", 1.0)
    events = recording(store)
    store.set_jobs({"PRE-364": job("PRE-364", "queued")})
    store.set_jobs({"PRE-364": job("PRE-364", "queued")})
    store.set_jobs({})
    store.set_jobs({})
    assert events == [JobChanged("PRE-364"), JobChanged("PRE-364")]
    assert store.jobs == {}


def test_which_jobs_show_and_block() -> None:
    store = Store(Workflow())
    store.set_issues(SAMPLE, "live", 1.0)
    store.set_jobs(
        {
            "PRE-364": job("PRE-364", "stalled"),
            "PRE-371": job("PRE-371", "failed"),
            "PRE-336": job("PRE-336", "failed", stage="build"),
            "PRE-391": job("PRE-391", "done"),
            "PRE-999": job("PRE-999", "running"),
        }
    )
    assert store.agents == {"PRE-364": "stalled", "PRE-371": "failed"}
    assert store.busy == {"PRE-364": "stalled", "PRE-999": "running"}


def test_counts_split_what_needs_you_into_waiting_and_failed() -> None:
    store = Store(Workflow())
    review = ("In Review", "started")
    store.set_issues(
        [
            issue(1, "Idle", "design"),
            issue(2, "Queued", "design"),
            issue(3, "Running", "design"),
            issue(4, "Review", "design", *review),
            issue(5, "Stalled", "design"),
            issue(6, "Failed", "design", *review),
            issue(7, "Closed", "design", "Done", "completed"),
        ],
        "live",
        1.0,
    )
    store.set_jobs(
        {
            "PRE-2": job("PRE-2", "queued"),
            "PRE-3": job("PRE-3", "running"),
            "PRE-5": job("PRE-5", "stalled"),
            "PRE-6": job("PRE-6", "failed"),
            "PRE-7": job("PRE-7", "failed"),
        }
    )
    assert store.counts == Counts(running=2, waiting=1, failed=2)


def test_comments_and_priming() -> None:
    store = Store(Workflow())
    events = recording(store)
    store.set_comments("PRE-1", [COMMENT])
    store.set_comments("PRE-1", [COMMENT])
    store.prime_comments("PRE-1", [])
    assert store.comments["PRE-1"] == (COMMENT,)
    store.prime_comments("PRE-2", [COMMENT])
    assert events == [CommentsChanged("PRE-1"), CommentsChanged("PRE-2")]


def test_selection() -> None:
    store = Store(Workflow())
    store.set_issues(SAMPLE, "live", 1.0)
    events = recording(store)
    store.select("PRE-336")
    store.select("PRE-336")
    assert store.selected_issue == SAMPLE[0]
    store.select("stage:design")
    assert store.selected_issue is None
    assert events == [SelectionChanged("PRE-336"), SelectionChanged("stage:design")]


def test_a_log_grows_per_run_and_starts_over_for_a_new_one() -> None:
    store = Store(Workflow())
    events = recording(store)
    first, second = {"type": "stage"}, {"type": "assistant"}
    store.add_log("PRE-1", 1.0, [first])
    store.add_log("PRE-1", 1.0, [second])
    store.add_log("PRE-1", 1.0, [])
    assert store.log == JobLog("PRE-1", 1.0, (first, second))
    store.add_log("PRE-1", 2.0, [])
    assert store.log == JobLog("PRE-1", 2.0)
    store.add_log("PRE-1", 2.0, [first])
    store.add_log("PRE-1", 2.0, [second], restart=True)
    assert store.log == JobLog("PRE-1", 2.0, (second,))
    store.add_log("PRE-2", 2.0, [first])
    assert store.log == JobLog("PRE-2", 2.0, (first,))
    assert events == [LogChanged("PRE-1")] * 5 + [LogChanged("PRE-2")]


def test_unsubscribe() -> None:
    store = Store(Workflow())
    events: list[Event] = []
    unsubscribe = store.subscribe(events.append)
    unsubscribe()
    store.select("PRE-1")
    assert events == []
