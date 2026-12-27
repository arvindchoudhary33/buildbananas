"""What bananad sends comes back as the same objects on the front end's side."""

import json
from dataclasses import asdict, replace
from typing import Any

import pytest
from conftest import issue, job

from buildbananas.bananad import wire
from buildbananas.bananad.wire import WireError
from buildbananas.core.jobs import Activity
from buildbananas.core.models import Comment
from buildbananas.core.workflow import Workflow
from buildbananas.services.chat import (
    ChatClosed,
    History,
    Notice,
    TextChunk,
    ToolCall,
    TurnEnded,
)
from buildbananas.services.chat_service import (
    Changed,
    Cleared,
    Closed,
    FinalReady,
    Line,
    QuestionAsked,
    Said,
    Unsent,
)
from buildbananas.state.store import Counts, ProjectEntry, Store, Sync, SyncChanged

LINES: list[Line] = [
    Cleared(),
    Said("Hello"),
    Changed(),
    Unsent("Not this"),
    Closed(),
    FinalReady(),
    QuestionAsked(),
    TextChunk("Hi"),
    ToolCall("Read", None),
    TurnEnded(True, "boom", 0.5),
    Notice("Opened"),
    ChatClosed("gone"),
    History(("Hello", TextChunk("Hi"), ToolCall("Read", "app.py"), Notice("Resumed"))),
]


def sent(data: Any) -> Any:
    """`data` as the other side of the socket reads it."""
    return json.loads(json.dumps(data))


def test_issues_comments_and_jobs_come_back_as_they_were_sent() -> None:
    blocked = replace(
        issue(2, "Two", "build", "In Progress", "started"),
        blockers=("PRE-1",),
        updated_at="2026-12-18T10:00:00Z",
    )
    assert wire.issue_from(sent(wire.issue_json(blocked))) == blocked

    comment = Comment("Ada", "Looks good", "2026-12-18T10:00:00Z")
    assert wire.comment_from(sent(wire.comment_json(comment))) == comment

    running = job("PRE-2", "running", "build")
    running.state.last_tool = "Edit"
    running = replace(running, activity=(Activity("Edit", "app.py", 3.0),))
    assert wire.job_from(sent(wire.job_json(running))) == running


def test_the_workflow_and_sync_come_back_from_a_snapshot_and_its_events() -> None:
    workflow = Workflow(project="Harness", team="Pre", gate="Review")
    assert wire.workflow_from(sent(asdict(workflow))) == workflow

    store = Store(workflow)
    store.sync = Sync("live", 12.5, refreshing=True, error="slow")
    event = wire.store_event(SyncChanged(), store)
    assert wire.sync_from(sent({"project": "/repo", **event})) == store.sync


def test_a_project_entry_comes_back_with_its_counts_or_its_error() -> None:
    loaded = ProjectEntry("/repo", "repo", Counts(1, 2, 0), None)
    broken = ProjectEntry("/gone", "gone", None, "/gone is not a git repo any more")
    for entry in (loaded, broken):
        assert wire.project_entry_from(sent(wire.project_entry(entry))) == entry


def test_every_chat_line_comes_back_as_it_was_sent() -> None:
    assert {wire.kind_of(line) for line in LINES} == {*wire.LINES, "history"}
    for line in LINES:
        assert wire.line_from(sent(wire.chat_line(line))) == line


@pytest.mark.parametrize(
    ("decode", "data", "problem"),
    [
        (wire.line_from, {"kind": "shouted", "text": "x"}, "Not a chat line: shouted"),
        (wire.line_from, {"kind": "said"}, "Not a Said"),
        (wire.line_from, {"kind": "history", "items": [{"kind": "x"}]}, "history item"),
        (wire.line_from, {"kind": "history", "items": [{"kind": "said"}]}, "said item"),
        (wire.comment_from, ["Ada"], "Comment is not an object"),
        (wire.job_from, {"status": "done"}, "JobState is not an object"),
    ],
)
def test_what_this_side_would_not_have_sent_is_refused(
    decode: Any, data: Any, problem: str
) -> None:
    with pytest.raises(WireError, match=problem):
        decode(data)


def test_an_issue_without_its_labels_is_refused() -> None:
    data = sent(wire.issue_json(issue(2, "Two", "build")))
    data["labels"] = "stage:build"
    with pytest.raises(WireError, match="labels is not a list"):
        wire.issue_from(data)


def test_a_custom_pipeline_comes_back_from_a_snapshot() -> None:
    workflow = Workflow(team="Pre", stages=("build", "verify"), gates=("verify",))
    assert wire.workflow_from(sent(asdict(workflow))) == workflow
