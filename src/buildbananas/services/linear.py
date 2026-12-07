import asyncio
from collections.abc import Callable

import httpx

from buildbananas.core.models import (
    CLOSED_STATUS_TYPES,
    DONE_STATUS,
    GATE_STATUS,
    NEW_STATUS,
    OPERATOR_TAG,
    STAGE_PREFIX,
    STAGES,
    STOPPED_STATUS,
    WORKING_STATUS,
    Comment,
    Issue,
    gate_problem,
    handoff_tag,
    sent_back_to,
)

API_URL = "https://api.linear.app/graphql"

# "A blocked by B" is stored once, as "B blocks A", so A finds it in inverseRelations.
ISSUE_FIELDS = """
  identifier
  updatedAt
  title
  description
  url
  state { name type }
  assignee { name }
  labels { nodes { name } }
  inverseRelations(first: 50) {
    nodes { type issue { identifier state { type } } }
  }
"""

# Paged by createdAt, which never changes: with updatedAt, an issue edited while
# the pages load moves behind the cursor and is missed.
ISSUES_QUERY = f"""
query Issues($project: String!, $after: String) {{
  issues(
    first: 100
    after: $after
    orderBy: createdAt
    filter: {{ project: {{ name: {{ eq: $project }} }} }}
  ) {{
    nodes {{ {ISSUE_FIELDS} }}
    pageInfo {{ hasNextPage endCursor }}
  }}
}}
"""

ISSUE_QUERY = f"""
query Issue($issue: String!) {{
  issue(id: $issue) {{ {ISSUE_FIELDS} }}
}}
"""

TEAM_REFS_QUERY = """
query TeamRefs($issue: String!) {
  issue(id: $issue) {
    team {
      states(first: 100) { nodes { id name } }
      labels(first: 250) { nodes { id name } }
    }
  }
}
"""

UPDATE_MUTATION = """
mutation Update($issue: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $issue, input: $input) { success }
}
"""

PROJECT_REFS_QUERY = """
query ProjectRefs($project: String!) {
  viewer { id }
  projects(first: 2, filter: { name: { eq: $project } }) {
    nodes {
      id
      teams(first: 2) {
        nodes {
          id
          states(first: 100) { nodes { id name } }
          labels(first: 250) { nodes { id name } }
        }
      }
    }
  }
}
"""

CREATE_MUTATION = """
mutation Create($input: IssueCreateInput!) {
  issueCreate(input: $input) { success issue { identifier } }
}
"""

COMMENTS_QUERY = """
query Comments($issue: String!, $after: String) {
  issue(id: $issue) {
    comments(first: 100, after: $after) {
      nodes { body createdAt user { name } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

COMMENT_MUTATION = """
mutation Comment($input: CommentCreateInput!) {
  commentCreate(input: $input) { success }
}
"""


class LinearError(Exception):
    pass


_client: httpx.AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def _shared_client() -> httpx.AsyncClient:
    # One client keeps the TLS connection to Linear open between requests.
    # A client is tied to the loop it connected on, so a new loop gets a new client.
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(timeout=30)
        _client_loop = loop
    return _client


async def close_client() -> None:
    if _client is not None and not _client.is_closed:
        await _client.aclose()


async def graphql(api_key: str, query: str, variables: dict) -> dict:
    try:
        response = await _shared_client().post(
            API_URL,
            json={"query": query, "variables": variables},
            headers={"Authorization": api_key},
        )
    except httpx.HTTPError as error:
        raise LinearError(f"Could not reach Linear: {error}") from error

    try:
        body = response.json()
    except ValueError:
        raise LinearError(f"Linear returned HTTP {response.status_code}") from None

    if body.get("errors"):
        raise LinearError(body["errors"][0]["message"])
    return body["data"]


async def _all_nodes(
    api_key: str,
    query: str,
    variables: dict,
    connection: Callable[[dict], dict],
) -> list[dict]:
    nodes: list[dict] = []
    after = None
    while True:
        data = await graphql(api_key, query, {**variables, "after": after})
        page = connection(data)
        nodes.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return nodes
        after = page["pageInfo"]["endCursor"]


async def fetch_issues(api_key: str, project: str) -> list[Issue]:
    """Most recently updated first."""
    nodes = await _all_nodes(
        api_key, ISSUES_QUERY, {"project": project}, lambda data: data["issues"]
    )
    nodes.sort(key=lambda node: node["updatedAt"], reverse=True)
    return [_issue(node) for node in nodes]


async def fetch_issue(api_key: str, identifier: str) -> Issue:
    data = await graphql(api_key, ISSUE_QUERY, {"issue": identifier})
    return _issue(data["issue"])


def _issue(node: dict) -> Issue:
    return Issue(
        identifier=node["identifier"],
        title=node["title"],
        status=node["state"]["name"],
        status_type=node["state"]["type"],
        assignee=(node["assignee"] or {}).get("name", "unassigned"),
        labels=tuple(label["name"] for label in node["labels"]["nodes"]),
        description=node["description"] or "",
        url=node["url"],
        blockers=tuple(
            relation["issue"]["identifier"]
            for relation in node["inverseRelations"]["nodes"]
            if relation["type"] == "blocks"
            and relation["issue"]
            and relation["issue"]["state"]["type"] not in CLOSED_STATUS_TYPES
        ),
        updated_at=node["updatedAt"],
    )


def check_gate(issue: Issue) -> None:
    problem = gate_problem(issue)
    if problem:
        raise LinearError(problem)


async def approve(api_key: str, issue: Issue) -> str:
    """Move the task on to its next stage, or past the last one to Done.

    Returns the stage it moved to, or `DONE_STATUS`.
    """
    check_gate(issue)
    position = STAGES.index(issue.stage) + 1
    if position == len(STAGES):
        await set_status(api_key, issue, DONE_STATUS)
        return DONE_STATUS
    next_stage = STAGES[position]
    await _update(api_key, issue, await _move_to(api_key, issue, next_stage))
    return next_stage


async def reject(api_key: str, issue: Issue, comment: str) -> str:
    """Send the task back with `comment`; returns the stage it went back to."""
    check_gate(issue)
    back = sent_back_to(issue.stage)
    # Before the comment, so a missing status or label writes nothing.
    update = await _move_to(api_key, issue, back)
    posted = await graphql(
        api_key,
        COMMENT_MUTATION,
        {"input": {"issueId": issue.identifier, "body": comment}},
    )
    if not posted["commentCreate"]["success"]:
        raise LinearError(f"Linear rejected the comment for {issue.identifier}")
    try:
        await _update(api_key, issue, update)
    except LinearError as error:
        raise LinearError(f"Comment posted, but {error}") from error
    return back


async def _move_to(api_key: str, issue: Issue, stage: str) -> dict[str, object]:
    """The update that sets In Progress at `stage`, swapping the stage label."""
    data = await graphql(api_key, TEAM_REFS_QUERY, {"issue": issue.identifier})
    team = data["issue"]["team"]
    states = {node["name"]: node["id"] for node in team["states"]["nodes"]}
    labels = {node["name"]: node["id"] for node in team["labels"]["nodes"]}
    wanted = {WORKING_STATUS: states.get(WORKING_STATUS)}
    if stage != issue.stage:
        for name in (STAGE_PREFIX + issue.stage, STAGE_PREFIX + stage):
            wanted[name] = labels.get(name)
    missing = [name for name, found in wanted.items() if not found]
    if missing:
        raise LinearError(f"Missing in Linear: {', '.join(missing)}")

    update: dict[str, object] = {"stateId": wanted[WORKING_STATUS]}
    if stage != issue.stage:
        update["removedLabelIds"] = [wanted[STAGE_PREFIX + issue.stage]]
        update["addedLabelIds"] = [wanted[STAGE_PREFIX + stage]]
    return update


async def _update(api_key: str, issue: Issue, update: dict[str, object]) -> None:
    result = await graphql(
        api_key, UPDATE_MUTATION, {"issue": issue.identifier, "input": update}
    )
    if not result["issueUpdate"]["success"]:
        raise LinearError(f"Linear rejected the update for {issue.identifier}")


async def fetch_comments(api_key: str, issue: Issue) -> list[Comment]:
    """Oldest first."""
    nodes = await _all_nodes(
        api_key,
        COMMENTS_QUERY,
        {"issue": issue.identifier},
        lambda data: data["issue"]["comments"],
    )
    nodes.sort(key=lambda n: n["createdAt"])
    return [
        Comment(
            author=(node["user"] or {}).get("name", "bot"),
            body=node["body"],
            created_at=node["createdAt"],
        )
        for node in nodes
    ]


async def set_status(api_key: str, issue: Issue, status: str) -> None:
    data = await graphql(api_key, TEAM_REFS_QUERY, {"issue": issue.identifier})
    states = {n["name"]: n["id"] for n in data["issue"]["team"]["states"]["nodes"]}
    if status not in states:
        raise LinearError(f"Missing in Linear: {status}")
    result = await graphql(
        api_key,
        UPDATE_MUTATION,
        {"issue": issue.identifier, "input": {"stateId": states[status]}},
    )
    if not result["issueUpdate"]["success"]:
        raise LinearError(f"Linear rejected the status change for {issue.identifier}")


async def create_issue(api_key: str, project: str, title: str) -> str:
    """A task at the first stage, assigned to you; returns its identifier."""
    data = await graphql(api_key, PROJECT_REFS_QUERY, {"project": project})
    projects = data["projects"]["nodes"]
    if len(projects) != 1:
        raise LinearError(f"Expected one Linear project named {project}")
    teams = projects[0]["teams"]["nodes"]
    if len(teams) != 1:
        raise LinearError(f"{project} must belong to exactly one team")
    team = teams[0]
    states = {node["name"]: node["id"] for node in team["states"]["nodes"]}
    labels = {node["name"]: node["id"] for node in team["labels"]["nodes"]}
    stage_label = STAGE_PREFIX + STAGES[0]
    missing = [
        name
        for name, found in ((NEW_STATUS, states), (stage_label, labels))
        if name not in found
    ]
    if missing:
        raise LinearError(f"Missing in Linear: {', '.join(missing)}")

    result = await graphql(
        api_key,
        CREATE_MUTATION,
        {
            "input": {
                "title": title,
                "teamId": team["id"],
                "projectId": projects[0]["id"],
                "stateId": states[NEW_STATUS],
                "labelIds": [labels[stage_label]],
                "assigneeId": data["viewer"]["id"],
            }
        },
    )
    created = result["issueCreate"]
    if not created["success"] or not created["issue"]:
        raise LinearError(f"Linear rejected the new task: {title}")
    return created["issue"]["identifier"]


async def finish_stage(api_key: str, issue: Issue, role: str, text: str) -> None:
    posted = await graphql(
        api_key,
        COMMENT_MUTATION,
        {
            "input": {
                "issueId": issue.identifier,
                "body": f"{handoff_tag(role)}\n\n{text}",
            }
        },
    )
    if not posted["commentCreate"]["success"]:
        raise LinearError(f"Linear rejected the handoff comment for {issue.identifier}")
    await set_status(api_key, issue, GATE_STATUS)


async def hand_on(api_key: str, issue: Issue, role: str, text: str, stage: str) -> None:
    """Post the handoff and move the task on to `stage`, In Progress, with no review."""
    # Before the comment, so a missing status or label writes nothing.
    update = await _move_to(api_key, issue, stage)
    posted = await graphql(
        api_key,
        COMMENT_MUTATION,
        {
            "input": {
                "issueId": issue.identifier,
                "body": f"{handoff_tag(role)}\n\n{text}",
            }
        },
    )
    if not posted["commentCreate"]["success"]:
        raise LinearError(f"Linear rejected the handoff comment for {issue.identifier}")
    try:
        await _update(api_key, issue, update)
    except LinearError as error:
        raise LinearError(f"Handoff posted, but {error}") from error


async def record_stop(api_key: str, identifier: str, note: str) -> None:
    """Leave a trace of a job that ended without a handoff, and free its task.

    Only In Progress goes back: any other status was set after the job started.
    """
    issue = await fetch_issue(api_key, identifier)
    await add_comment(api_key, issue, f"{OPERATOR_TAG} {note}")
    if issue.status == WORKING_STATUS:
        await set_status(api_key, issue, STOPPED_STATUS)


async def add_comment(api_key: str, issue: Issue, body: str) -> None:
    posted = await graphql(
        api_key,
        COMMENT_MUTATION,
        {"input": {"issueId": issue.identifier, "body": body}},
    )
    if not posted["commentCreate"]["success"]:
        raise LinearError(f"Linear rejected the comment for {issue.identifier}")
