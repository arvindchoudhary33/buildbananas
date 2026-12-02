from dataclasses import dataclass

STAGE_PREFIX = "stage: "


@dataclass(frozen=True)
class Issue:
    identifier: str
    title: str
    status: str
    assignee: str
    labels: tuple[str, ...]
    description: str
    url: str

    @property
    def stage(self) -> str:
        for label in self.labels:
            if label.startswith(STAGE_PREFIX):
                return label.removeprefix(STAGE_PREFIX)
        return "-"
