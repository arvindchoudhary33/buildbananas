from collections.abc import Sequence
from dataclasses import dataclass

from buildbananas.core.workflow import Workflow

STAGE_PREFIX = "stage: "
STAGES = ("design", "build", "verify")
ROLES = {"design": "designer", "build": "builder", "verify": "verifier"}
# Sending a verification back reworks the build it checked.
SENT_BACK_TO = {"verify": "build"}
# A stage that needs no review of its own: its job runs the next stage straight away.
RUNS_ON = {"build": "verify"}
CLOSED_STATUS_TYPES = ("completed", "canceled")
HANDOFF_PREFIX = "**["
# The agents whose comments are a stage's handoff; other tagged comments are feedback.
HANDOFF_ROLES = tuple(ROLES.values())
CONSOLE_TAG = "**[console]**"
# Records agents never see: a job that ended without a handoff, the summary of an
# agent's compacted context, and the handoff of one of your own sessions.
OPERATOR_TAG = "**[operator]**"
COMPACTION_TAG = "**[compaction]**"
SESSION_HANDOFF_TAG = "**[session handoff]**"


@dataclass(frozen=True)
class Issue:
    identifier: str
    title: str
    status: str
    status_type: str
    assignee: str
    labels: tuple[str, ...]
    description: str
    url: str
    # Only the blocking tasks that are not done or canceled yet.
    blockers: tuple[str, ...] = ()
    # Linear's ISO time; empty when unknown.
    updated_at: str = ""

    @property
    def closed(self) -> bool:
        return self.status_type in CLOSED_STATUS_TYPES

    @property
    def stage(self) -> str:
        for label in self.labels:
            if label.startswith(STAGE_PREFIX):
                return label.removeprefix(STAGE_PREFIX)
        return "-"


@dataclass(frozen=True)
class Comment:
    author: str
    body: str
    created_at: str

    @property
    def is_handoff(self) -> bool:
        return any(self.body.startswith(handoff_tag(role)) for role in HANDOFF_ROLES)

    @property
    def is_verification(self) -> bool:
        return self.body.startswith(handoff_tag("verifier"))

    @property
    def is_feedback(self) -> bool:
        """What an agent reworking a stage reads: your notes, and the verifier's findings."""
        return (not self.is_handoff or self.is_verification) and not self.is_record

    @property
    def is_record(self) -> bool:
        return self.body.startswith((OPERATOR_TAG, COMPACTION_TAG, SESSION_HANDOFF_TAG))


def split_discussion(comments: Sequence[Comment]) -> tuple[str | None, list[Comment]]:
    """The latest handoff, and the comments made after it."""
    handoff: str | None = None
    feedback: list[Comment] = []
    for comment in comments:
        if comment.is_handoff:
            handoff, feedback = comment.body, []
        else:
            feedback.append(comment)
    return handoff, feedback


def role_of(stage: str) -> str:
    return ROLES.get(stage, "designer")


def sent_back_to(stage: str) -> str:
    return SENT_BACK_TO.get(stage, stage)


def runs_on(stage: str) -> str | None:
    return RUNS_ON.get(stage)


def handoff_tag(role: str) -> str:
    return f"{HANDOFF_PREFIX}{role}]**"


def latest_handoff(comments: Sequence[Comment], role: str) -> str | None:
    prefix = handoff_tag(role)
    for comment in reversed(comments):
        if comment.body.startswith(prefix):
            return comment.body
    return None


def gate_problem(issue: Issue, workflow: Workflow) -> str | None:
    if issue.status != workflow.gate:
        return f"{issue.identifier} is not waiting at a gate ({issue.status})"
    if issue.stage not in STAGES:
        return f"{issue.identifier} has no stage label"
    return None


def needs_you(issue: Issue, agent: str | None, workflow: Workflow) -> bool:
    """Waiting for review, or an agent that stalled or failed and wants a decision."""
    if issue.closed:
        return False
    return agent in ("stalled", "failed") or (
        agent is None and issue.status == workflow.gate
    )
