"""The service layer's state and events as JSON, for front ends over the socket,
and back: a front end rebuilds the same objects the services hold."""

import re
from dataclasses import asdict
from pathlib import Path
from typing import Any, get_args

from buildbananas.core.jobs import Activity, Job, JobState
from buildbananas.core.models import Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services.chat import History, HistoryItem
from buildbananas.services.chat_service import ChatService, Line
from buildbananas.services.project import ProjectService
from buildbananas.state.store import (
    CommentsChanged,
    CommentsFailed,
    Event,
    FinishingChanged,
    IssuesChanged,
    JobChanged,
    JobEnded,
    Notice,
    Store,
    Sync,
    SyncChanged,
    TaskCreated,
)

Json = dict[str, Any]


class WireError(ValueError):
    """JSON that is not what this side of the socket would have sent."""


def kind_name(kind: type) -> str:
    """`TurnEnded` is `turn_ended`."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", kind.__name__).lower()


def kind_of(value: object) -> str:
    return kind_name(type(value))


def issue_json(issue: Issue) -> Json:
    return {**asdict(issue), "stage": issue.stage, "closed": issue.closed}


def comment_json(comment: Comment) -> Json:
    return asdict(comment)


def job_json(job: Job) -> Json:
    return {**asdict(job), "active": job.active}


def snapshot(project: ProjectService, key: str) -> Json:
    """Everything a front end shows, to start from before events arrive."""
    store = project.store
    return {
        "project": key,
        "workflow": asdict(project.tasks.workflow),
        "issues": [issue_json(issue) for issue in store.issues.values()],
        "jobs": {i: job_json(job) for i, job in store.jobs.items()},
        # The status of each job the board shows, by task.
        "agents": store.agents,
        "sync": asdict(store.sync),
        "finishing": sorted(store.finishing),
        "chat": chat_state(project.chats),
        "transcript": [chat_line(line) for line in project.chats.transcript],
    }


def project_entry(key: str, store: Store | None, error: str | None) -> Json:
    """A project in the overview: its counts, or why it did not load."""
    return {
        "path": key,
        "name": Path(key).name,
        "counts": asdict(store.counts) if store else None,
        "error": error,
    }


def store_event(event: Event, store: Store) -> Json | None:
    """None for what only one front end's view holds: its selection, filter and log."""
    match event:
        case IssuesChanged(changed, removed):
            return {
                "type": "issues",
                "changed": [issue_json(store.issues[i]) for i in sorted(changed)],
                "removed": sorted(removed),
            }
        case JobChanged(identifier):
            job = store.jobs.get(identifier)
            return {
                "type": "job",
                "identifier": identifier,
                "job": job_json(job) if job else None,
            }
        case CommentsChanged(identifier):
            comments = store.comments.get(identifier, ())
            return {
                "type": "comments",
                "identifier": identifier,
                "comments": [comment_json(c) for c in comments],
            }
        case CommentsFailed(identifier, error):
            return {"type": "comments_failed", "identifier": identifier, "error": error}
        case Notice(text, severity):
            return {"type": "notice", "text": text, "severity": severity}
        case JobEnded(job):
            return {"type": "job_ended", "job": job_json(job)}
        case TaskCreated(identifier):
            return {"type": "task_created", "identifier": identifier}
        case SyncChanged():
            return {"type": "sync", **asdict(store.sync)}
        case FinishingChanged():
            return {"type": "finishing", "tasks": sorted(store.finishing)}
    return None


def chat_line(line: Line) -> Json:
    if isinstance(line, History):
        return {"kind": "history", "items": [history_item(i) for i in line.items]}
    return {"kind": kind_of(line), **asdict(line)}


def history_item(item: HistoryItem) -> Json:
    if isinstance(item, str):
        return {"kind": "said", "text": item}
    return {"kind": kind_of(item), **asdict(item)}


def chat_state(chats: ChatService) -> Json:
    """The open chat, as its header and keys need it."""
    return {
        "open": chats.is_open,
        "generation": chats.generation,
        "identifier": chats.identifier,
        "stage": chats.stage,
        "role": chats.role,
        "console": chats.console,
        "steering": chats.steering,
        "state": chats.state,
        "status": chats.status(),
        "busy": chats.busy,
        "problem": chats.problem() if chats.is_open else None,
        "cost_usd": chats.cost_usd,
        "context_tokens": chats.context_tokens,
        "final_ready": chats.final is not None,
        "questions": [
            {"id": question.id, "title": question.title, "text": question.text}
            for question in chats.questions
        ],
    }


LINES: dict[str, type] = {
    kind_name(kind): kind for kind in get_args(Line) if kind is not History
}
HISTORY_ITEMS: dict[str, type] = {
    kind_name(kind): kind for kind in get_args(HistoryItem) if kind is not str
}


def issue_from(data: Json) -> Issue:
    fields = {k: v for k, v in data.items() if k not in ("stage", "closed")}
    return built(
        Issue,
        {
            **fields,
            "labels": listed(fields, "labels"),
            "blockers": listed(fields, "blockers"),
        },
    )


def comment_from(data: Json) -> Comment:
    return built(Comment, data)


def job_from(data: Json) -> Job:
    fields = {k: v for k, v in data.items() if k != "active"}
    return built(
        Job,
        {
            **fields,
            "state": built(JobState, fields.get("state")),
            "activity": tuple(built(Activity, a) for a in listed(fields, "activity")),
        },
    )


def workflow_from(data: Json) -> Workflow:
    return built(Workflow, data)


def sync_from(data: Json) -> Sync:
    """From a snapshot's `sync`, or a `sync` event."""
    return built(Sync, {k: v for k, v in data.items() if k not in ("type", "project")})


def line_from(data: Json) -> Line:
    fields = {k: v for k, v in data.items() if k != "kind"}
    kind = data.get("kind")
    if kind == "history":
        return History(tuple(history_item_from(i) for i in listed(fields, "items")))
    if kind not in LINES:
        raise WireError(f"Not a chat line: {kind}")
    return built(LINES[kind], fields)


def history_item_from(data: Json) -> HistoryItem:
    fields = {k: v for k, v in data.items() if k != "kind"}
    kind = data.get("kind")
    if kind == "said":
        if not isinstance(text := fields.get("text"), str):
            raise WireError("A said item's text is not a string")
        return text
    if kind not in HISTORY_ITEMS:
        raise WireError(f"Not a history item: {kind}")
    return built(HISTORY_ITEMS[kind], fields)


def listed(fields: Json, name: str) -> tuple[Any, ...]:
    value = fields.get(name)
    if not isinstance(value, list | tuple):
        raise WireError(f"{name} is not a list")
    return tuple(value)


def built[T](kind: type[T], fields: object) -> T:
    if not isinstance(fields, dict):
        raise WireError(f"{kind.__name__} is not an object")
    try:
        return kind(**fields)
    except TypeError as error:
        raise WireError(f"Not a {kind.__name__}: {error}") from error
