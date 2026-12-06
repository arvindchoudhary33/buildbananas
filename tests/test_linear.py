import re

import pytest
from conftest import issue

from buildbananas.core.models import Issue
from buildbananas.services import linear


def issue_node(number: int, updated_at: str) -> dict:
    return {
        "identifier": f"PRE-{number}",
        "title": f"Task {number}",
        "description": None,
        "url": f"https://linear.app/prepre/issue/PRE-{number}",
        "updatedAt": updated_at,
        "state": {"name": "Todo", "type": "unstarted"},
        "assignee": None,
        "labels": {"nodes": []},
        "inverseRelations": {"nodes": []},
    }


def comment_node(minute: int) -> dict:
    return {
        "body": f"comment {minute}",
        "createdAt": f"2026-12-01T10:{minute:02d}:00Z",
        "user": {"name": "arvind"},
    }


def serve_pages(monkeypatch: pytest.MonkeyPatch, pages: list[dict]) -> list[dict]:
    """Answers each query with the next page, keyed by the cursor it was sent."""
    sent: list[dict] = []
    by_cursor = {None: pages[0], **{f"c{i}": page for i, page in enumerate(pages[1:])}}

    async def graphql(api_key: str, query: str, variables: dict) -> dict:
        sent.append(variables)
        return by_cursor[variables["after"]]

    monkeypatch.setattr(linear, "graphql", graphql)
    return sent


def page_info(index: int, last: bool) -> dict:
    return {"hasNextPage": not last, "endCursor": None if last else f"c{index}"}


async def test_fetch_issues_follows_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = serve_pages(
        monkeypatch,
        [
            {
                "issues": {
                    "nodes": [
                        issue_node(n, f"2026-12-01T10:00:{n:02d}Z") for n in (1, 2)
                    ],
                    "pageInfo": page_info(0, last=False),
                }
            },
            {
                "issues": {
                    "nodes": [issue_node(3, "2026-12-01T09:00:00Z")],
                    "pageInfo": page_info(1, last=False),
                }
            },
            {
                "issues": {
                    "nodes": [issue_node(4, "2026-12-02T10:00:00Z")],
                    "pageInfo": page_info(2, last=True),
                }
            },
        ],
    )

    issues = await linear.fetch_issues("key", "Agent Workflow Harness")

    assert [variables["after"] for variables in sent] == [None, "c0", "c1"]
    assert all(v["project"] == "Agent Workflow Harness" for v in sent)
    assert [task.identifier for task in issues] == ["PRE-4", "PRE-2", "PRE-1", "PRE-3"]
    assert all(isinstance(task, Issue) for task in issues)
    assert issues[0].updated_at == "2026-12-02T10:00:00Z"


async def test_fetch_comments_follows_every_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_pages(
        monkeypatch,
        [
            {
                "issue": {
                    "comments": {
                        "nodes": [comment_node(5), comment_node(1)],
                        "pageInfo": page_info(0, last=False),
                    }
                }
            },
            {
                "issue": {
                    "comments": {
                        "nodes": [comment_node(3)],
                        "pageInfo": page_info(1, last=True),
                    }
                }
            },
        ],
    )
    comments = await linear.fetch_comments("key", issue(374, "TUI redesign", "design"))

    assert [variables["after"] for variables in sent] == [None, "c0"]
    assert [comment.body for comment in comments] == [
        "comment 1",
        "comment 3",
        "comment 5",
    ]


def project_refs(teams: int = 1, labels: tuple[str, ...] = ("stage: design",)) -> dict:
    team = {
        "id": "team",
        "states": {"nodes": [{"id": "todo", "name": "Todo"}]},
        "labels": {"nodes": [{"id": f"id-{name}", "name": name} for name in labels]},
    }
    return {
        "viewer": {"id": "me"},
        "projects": {"nodes": [{"id": "project", "teams": {"nodes": [team] * teams}}]},
    }


def serve_create(
    monkeypatch: pytest.MonkeyPatch, refs: dict, created: dict | None = None
) -> list[dict]:
    sent: list[dict] = []

    async def graphql(api_key: str, query: str, variables: dict) -> dict:
        sent.append(variables)
        if query == linear.PROJECT_REFS_QUERY:
            return refs
        assert query == linear.CREATE_MUTATION
        return {
            "issueCreate": created
            or {"success": True, "issue": {"identifier": "PRE-500"}}
        }

    monkeypatch.setattr(linear, "graphql", graphql)
    return sent


async def test_create_issue_starts_at_design_assigned_to_you(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_create(monkeypatch, project_refs())

    identifier = await linear.create_issue("key", "Agent Workflow Harness", "Fix it")

    assert identifier == "PRE-500"
    assert sent == [
        {"project": "Agent Workflow Harness"},
        {
            "input": {
                "title": "Fix it",
                "teamId": "team",
                "projectId": "project",
                "stateId": "todo",
                "labelIds": ["id-stage: design"],
                "assigneeId": "me",
            }
        },
    ]


@pytest.mark.parametrize(
    ("refs", "message"),
    [
        ({"viewer": {"id": "me"}, "projects": {"nodes": []}}, "one Linear project"),
        (project_refs(teams=2), "exactly one team"),
        (project_refs(labels=()), "Missing in Linear: stage: design"),
    ],
)
async def test_create_issue_refuses_before_writing(
    monkeypatch: pytest.MonkeyPatch, refs: dict, message: str
) -> None:
    sent = serve_create(monkeypatch, refs)

    with pytest.raises(linear.LinearError, match=message):
        await linear.create_issue("key", "Agent Workflow Harness", "Fix it")
    assert len(sent) == 1


async def test_create_issue_reports_a_rejected_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_create(monkeypatch, project_refs(), {"success": False, "issue": None})

    with pytest.raises(linear.LinearError, match="rejected the new task: Fix it"):
        await linear.create_issue("key", "Agent Workflow Harness", "Fix it")


def test_project_refs_bounds_every_list() -> None:
    # Linear multiplies nested list sizes; an unbounded one defaults to 50 and
    # pushed this query past its complexity limit.
    lists = re.findall(r"(\w+)(\([^)]*\))?\s*\{\s*nodes", linear.PROJECT_REFS_QUERY)
    assert [name for name, _ in lists] == ["projects", "teams", "states", "labels"]
    assert all("first:" in args for _, args in lists)
