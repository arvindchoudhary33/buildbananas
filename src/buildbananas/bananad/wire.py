"""The service layer's state and events as JSON, for front ends over the socket."""

import re
from dataclasses import asdict
from typing import Any

from buildbananas.core.jobs import Job
from buildbananas.core.models import Comment, Issue
from buildbananas.services.chat import History, HistoryItem
from buildbananas.services.chat_service import ChatService, Line
from buildbananas.services.project import ProjectService
from buildbananas.state.store import (
    CommentsChanged,
    CommentsFailed,
    Event,
    IssuesChanged,
    JobChanged,
    JobEnded,
    Notice,
    Store,
    SyncChanged,
    TaskCreated,
)

Json = dict[str, Any]


def kind_of(value: object) -> str:
    """`TurnEnded` is `turn_ended`."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", type(value).__name__).lower()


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
        "chat": chat_state(project.chats),
        "transcript": [chat_line(line) for line in project.chats.transcript],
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
    session = chats.session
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
        "problem": chats.problem() if chats.is_open else None,
        "cost_usd": chats.cost_usd,
        "context_tokens": session.context_tokens if session else 0,
        "final_ready": chats.final is not None,
        "questions": [
            {"title": question.title, "text": question.text}
            for question in chats.questions
        ],
    }
