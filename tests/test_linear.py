import re

import pytest
from conftest import issue

from buildbananas.core.models import Issue
from buildbananas.core.workflow import Workflow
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

    issues = await linear.fetch_issues("key", "Agent Workflow Harness", None)

    assert [variables["after"] for variables in sent] == [None, "c0", "c1"]
    assert all(
        v["filter"] == {"project": {"name": {"eq": "Agent Workflow Harness"}}}
        for v in sent
    )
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

    identifier = await linear.create_issue("key", Workflow(), "Fix it")

    assert identifier == "PRE-500"
    assert sent == [
        {"project": "Agent Workflow Harness", "teams": {}},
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


async def test_create_issue_sends_a_description_when_there_is_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_create(monkeypatch, project_refs())
    await linear.create_issue("key", Workflow(), "Fix it", "## Why\n\nIt is slow.")
    assert sent[-1]["input"]["description"] == "## Why\n\nIt is slow."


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
        await linear.create_issue("key", Workflow(), "Fix it")
    assert len(sent) == 1


async def test_create_issue_reports_a_rejected_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_create(monkeypatch, project_refs(), {"success": False, "issue": None})

    with pytest.raises(linear.LinearError, match="rejected the new task: Fix it"):
        await linear.create_issue("key", Workflow(), "Fix it")


def test_project_refs_bounds_every_list() -> None:
    # Linear multiplies nested list sizes; an unbounded one defaults to 50 and
    # pushed this query past its complexity limit.
    lists = re.findall(r"(\w+)(\([^)]*\))?\s*\{\s*nodes", linear.PROJECT_REFS_QUERY)
    assert [name for name, _ in lists] == ["projects", "teams", "states", "labels"]
    assert all("first:" in args for _, args in lists)


def team_refs(labels: tuple[str, ...] = ("design", "build", "verify")) -> dict:
    states = ("In Progress", "In Review", "Done")
    return {
        "issue": {
            "team": {
                "states": {"nodes": [{"id": s, "name": s} for s in states]},
                "labels": {
                    "nodes": [{"id": f"id-{n}", "name": f"stage: {n}"} for n in labels]
                },
            }
        }
    }


def serve_writes(monkeypatch: pytest.MonkeyPatch, refs: dict) -> list[dict]:
    """Answers the refs query with `refs`, and accepts every write."""
    sent: list[dict] = []

    async def graphql(api_key: str, query: str, variables: dict) -> dict:
        sent.append(variables)
        if query == linear.TEAM_REFS_QUERY:
            return refs
        if query == linear.COMMENT_MUTATION:
            return {"commentCreate": {"success": True}}
        return {"issueUpdate": {"success": True}}

    monkeypatch.setattr(linear, "graphql", graphql)
    return sent


async def test_approve_moves_the_task_to_the_next_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs())
    build = issue(1, "Task", "build", "In Review", "started")

    assert await linear.approve("key", Workflow(), build) == "verify"
    assert sent[-1]["input"] == {
        "stateId": "In Progress",
        "removedLabelIds": ["id-build"],
        "addedLabelIds": ["id-verify"],
    }


async def test_approving_the_verification_marks_the_task_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs())
    verify = issue(1, "Task", "verify", "In Review", "started")

    assert await linear.approve("key", Workflow(), verify) == "Done"
    assert sent[-1]["input"] == {"stateId": "Done"}


async def test_reject_keeps_the_stage_and_sets_in_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs())
    design = issue(1, "Task", "design", "In Review", "started")

    assert await linear.reject("key", Workflow(), design, "More detail") == "design"
    assert sent[1]["input"] == {"issueId": "PRE-1", "body": "More detail"}
    assert sent[2]["input"] == {"stateId": "In Progress"}


async def test_rejecting_the_verification_sends_the_task_back_to_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs())
    verify = issue(1, "Task", "verify", "In Review", "started")

    assert await linear.reject("key", Workflow(), verify, "The test fails") == "build"
    assert sent[1]["input"] == {"issueId": "PRE-1", "body": "The test fails"}
    assert sent[2]["input"] == {
        "stateId": "In Progress",
        "removedLabelIds": ["id-verify"],
        "addedLabelIds": ["id-build"],
    }


async def test_reject_writes_nothing_when_the_build_label_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs(labels=("design", "verify")))
    verify = issue(1, "Task", "verify", "In Review", "started")

    with pytest.raises(linear.LinearError, match="Missing in Linear: stage: build"):
        await linear.reject("key", Workflow(), verify, "The test fails")
    assert len(sent) == 1


async def test_hand_on_posts_the_handoff_and_moves_the_task_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs())
    build = issue(1, "Task", "build", "In Progress", "started")

    await linear.hand_on("key", Workflow(), build, "builder", "Built it.", "verify")
    assert sent[1]["input"] == {
        "issueId": "PRE-1",
        "body": "**[builder]**\n\nBuilt it.",
    }
    assert sent[2]["input"] == {
        "stateId": "In Progress",
        "removedLabelIds": ["id-build"],
        "addedLabelIds": ["id-verify"],
    }


async def test_hand_on_writes_nothing_when_the_verify_label_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs(labels=("design", "build")))
    build = issue(1, "Task", "build", "In Progress", "started")

    with pytest.raises(linear.LinearError, match="Missing in Linear: stage: verify"):
        await linear.hand_on("key", Workflow(), build, "builder", "Built it.", "verify")
    assert len(sent) == 1


async def test_fetch_issues_keeps_to_the_configured_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_pages(
        monkeypatch, [{"issues": {"nodes": [], "pageInfo": page_info(0, last=True)}}]
    )
    await linear.fetch_issues("key", "Payments", "Platform")
    assert sent[0]["filter"] == {
        "project": {"name": {"eq": "Payments"}},
        "team": {"name": {"eq": "Platform"}},
    }


async def test_create_issue_uses_the_configured_team_and_new_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refs = project_refs()
    refs["projects"]["nodes"][0]["teams"]["nodes"][0]["states"]["nodes"] = [
        {"id": "ready", "name": "Ready"}
    ]
    sent = serve_create(monkeypatch, refs)
    chosen = Workflow(project="Payments", team="Platform", new="Ready")

    await linear.create_issue("key", chosen, "Fix it")

    assert sent[0] == {"project": "Payments", "teams": {"name": {"eq": "Platform"}}}
    assert sent[1]["input"]["stateId"] == "ready"


async def test_create_issue_refuses_a_project_outside_the_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_create(monkeypatch, project_refs(teams=0))
    with pytest.raises(
        linear.LinearError, match="Payments is not in the team Platform"
    ):
        await linear.create_issue(
            "key", Workflow(project="Payments", team="Platform"), "Fix it"
        )
    assert len(sent) == 1


async def test_record_stop_frees_the_task_with_the_configured_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []

    async def fetch_issue(api_key: str, identifier: str) -> Issue:
        return issue(7, "Fix it", "build", status="Doing", status_type="started")

    async def add_comment(api_key: str, task: Issue, body: str) -> None:
        calls.append(("comment", body))

    async def set_status(api_key: str, task: Issue, status: str) -> None:
        calls.append(("status", status))

    monkeypatch.setattr(linear, "fetch_issue", fetch_issue)
    monkeypatch.setattr(linear, "add_comment", add_comment)
    monkeypatch.setattr(linear, "set_status", set_status)

    await linear.record_stop(
        "key", Workflow(working="Doing", new="Ready"), "PRE-7", "stopped"
    )

    assert calls == [("comment", "**[operator]** stopped"), ("status", "Ready")]


def team_node(labels: tuple[str, ...] = ("stage: design", "Bug")) -> dict:
    return {
        "id": "team-id",
        "name": "Platform",
        "key": "PLT",
        "states": {
            "nodes": [
                {"name": "Done", "type": "completed", "position": 3},
                {"name": "Todo", "type": "unstarted", "position": 1},
                {"name": "In Progress", "type": "started", "position": 2},
            ]
        },
        "labels": {"nodes": [{"name": name} for name in labels]},
        "projects": {
            "nodes": [{"name": "Payments"}],
            "pageInfo": {"hasNextPage": True},
        },
    }


def serve_setup(
    monkeypatch: pytest.MonkeyPatch,
    teams: list[dict],
    project_teams: tuple[str, ...] = ("Platform",),
    label_answers: tuple[bool, ...] = (True, True, True),
    project_found: bool = True,
    project_created: bool = True,
) -> list[tuple[str, dict]]:
    sent: list[tuple[str, dict]] = []
    answers = iter(label_answers)

    async def graphql(api_key: str, query: str, variables: dict) -> dict:
        sent.append((query, variables))
        if query == linear.TEAM_QUERY:
            return {"teams": {"nodes": teams}}
        if query == linear.PROJECT_TEAMS_QUERY:
            nodes = [{"teams": {"nodes": [{"name": n} for n in project_teams]}}]
            return {"projects": {"nodes": nodes if project_found else []}}
        if query == linear.PROJECT_MUTATION:
            return {"projectCreate": {"success": project_created}}
        assert query == linear.LABEL_MUTATION
        return {"issueLabelCreate": {"success": next(answers)}}

    monkeypatch.setattr(linear, "graphql", graphql)
    return sent


async def test_fetch_team_lists_statuses_in_linears_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_setup(monkeypatch, [team_node()])
    team = await linear.fetch_team("key", "Platform")
    assert list(team.states.items()) == [
        ("Todo", "unstarted"),
        ("In Progress", "started"),
        ("Done", "completed"),
    ]
    assert team.projects == ("Payments",)
    assert team.more_projects
    assert team.missing_stage_labels() == ["stage: build", "stage: verify"]


async def test_fetch_team_needs_exactly_one_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_setup(monkeypatch, [])
    with pytest.raises(linear.LinearError, match="one Linear team named Nope, found 0"):
        await linear.fetch_team("key", "Nope")


async def test_check_workflow_reports_every_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_setup(monkeypatch, [team_node()], project_teams=("Other",))
    chosen = Workflow(team="Platform", project="Payments", gate="In Review")
    with pytest.raises(linear.LinearError) as raised:
        await linear.check_workflow("key", chosen)
    assert str(raised.value) == (
        "the project Payments is not in Platform; "
        "Platform has no status In Review (for gate); "
        "Platform has no status Canceled (for canceled)"
    )


async def test_create_stage_labels_creates_only_the_missing_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_setup(monkeypatch, [team_node()])
    assert await linear.create_stage_labels("key", "Platform") == [
        "stage: build",
        "stage: verify",
    ]
    assert [
        variables for query, variables in sent if query == linear.LABEL_MUTATION
    ] == [
        {"input": {"name": "stage: build", "teamId": "team-id"}},
        {"input": {"name": "stage: verify", "teamId": "team-id"}},
    ]


async def test_a_rejected_label_says_what_was_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_setup(monkeypatch, [team_node()], label_answers=(True, False))
    with pytest.raises(
        linear.LinearError,
        match=r"^Linear rejected the label stage: verify after creating stage: build$",
    ):
        await linear.create_stage_labels("key", "Platform")


async def test_create_project_puts_it_in_the_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_setup(monkeypatch, [team_node()], project_found=False)
    await linear.create_project("key", "Platform", "Checkout")
    assert [v for q, v in sent if q == linear.PROJECT_MUTATION] == [
        {"input": {"name": "Checkout", "teamIds": ["team-id"]}}
    ]


async def test_create_project_refuses_a_name_already_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_setup(monkeypatch, [team_node()])
    with pytest.raises(
        linear.LinearError, match=r"^A project named Payments already exists$"
    ):
        await linear.create_project("key", "Platform", "Payments")
    assert linear.PROJECT_MUTATION not in [query for query, _ in sent]


async def test_a_rejected_project_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_setup(monkeypatch, [team_node()], project_found=False, project_created=False)
    with pytest.raises(
        linear.LinearError, match=r"^Linear rejected the project Checkout$"
    ):
        await linear.create_project("key", "Platform", "Checkout")


SKIP_DESIGN = Workflow(team="Pre", stages=("build", "verify"), gates=("verify",))
GATED_BUILD = Workflow(
    team="Pre", stages=("build", "verify"), gates=("build", "verify")
)


async def test_a_task_starts_at_the_pipelines_first_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_create(monkeypatch, project_refs(labels=("stage: build",)))

    await linear.create_issue("key", SKIP_DESIGN, "Fix it")

    assert sent[1]["input"]["labelIds"] == ["id-stage: build"]


async def test_approving_a_gated_build_moves_it_to_verify_and_a_gated_verify_to_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs())
    build = issue(1, "Task", "build", "In Review", "started")
    assert await linear.approve("key", GATED_BUILD, build) == "verify"
    verify = issue(1, "Task", "verify", "In Review", "started")
    assert await linear.approve("key", GATED_BUILD, verify) == "Done"
    assert sent[-1]["input"] == {"stateId": "Done"}


async def test_a_gated_build_before_the_verification_is_not_sent_back_a_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = serve_writes(monkeypatch, team_refs())
    verify = issue(1, "Task", "verify", "In Review", "started")

    assert await linear.reject("key", GATED_BUILD, verify, "No") == "verify"
    assert sent[2]["input"] == {"stateId": "In Progress"}


async def test_a_task_in_a_stage_the_pipeline_skips_cannot_be_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_writes(monkeypatch, team_refs())
    design = issue(1, "Task", "design", "In Review", "started")

    with pytest.raises(linear.LinearError, match="does not run"):
        await linear.approve("key", SKIP_DESIGN, design)
