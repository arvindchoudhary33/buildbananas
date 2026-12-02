from dataclasses import dataclass

STAGE_PREFIX = "stage: "
STAGES = ("design", "build", "verify")
GATE_STATUS = "In Review"
WORKING_STATUS = "In Progress"
CLOSED_STATUS_TYPES = ("completed", "canceled")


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

    @property
    def closed(self) -> bool:
        return self.status_type in CLOSED_STATUS_TYPES

    @property
    def stage(self) -> str:
        for label in self.labels:
            if label.startswith(STAGE_PREFIX):
                return label.removeprefix(STAGE_PREFIX)
        return "-"


def gate_problem(issue: Issue) -> str | None:
    if issue.status != GATE_STATUS:
        return f"{issue.identifier} is not waiting at a gate ({issue.status})"
    if issue.stage not in STAGES:
        return f"{issue.identifier} has no stage label"
    return None
