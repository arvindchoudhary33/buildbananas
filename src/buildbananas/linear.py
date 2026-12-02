import asyncio
from dataclasses import dataclass

import httpx

API_URL = "https://api.linear.app/graphql"
STAGE_PREFIX = "stage: "
STAGES = ("design", "build", "verify")
GATE_STATUS = "In Review"
WORKING_STATUS = "In Progress"
HANDOFF_PREFIX = "**["

ISSUES_QUERY = """
query Issues($project: String!) {
  issues(
    first: 100
    orderBy: updatedAt
    filter: { project: { name: { eq: $project } } }
  ) {
    nodes {
      identifier
      title
      description
      url
      state { name }
      assignee { name }
      labels { nodes { name } }
    }
  }
}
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

COMMENTS_QUERY = """
query Comments($issue: String!) {
  issue(id: $issue) {
    comments(first: 50) { nodes { body createdAt user { name } } }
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


async def fetch_issues(api_key: str, project: str) -> list[Issue]:
    data = await graphql(api_key, ISSUES_QUERY, {"project": project})
    return [
        Issue(
            identifier=node["identifier"],
            title=node["title"],
            status=node["state"]["name"],
            assignee=(node["assignee"] or {}).get("name", "unassigned"),
            labels=tuple(label["name"] for label in node["labels"]["nodes"]),
            description=node["description"] or "",
            url=node["url"],
        )
        for node in data["issues"]["nodes"]
    ]


def check_gate(issue: Issue) -> None:
    if issue.status != GATE_STATUS:
        raise LinearError(
            f"{issue.identifier} is not waiting at a gate ({issue.status})"
        )
    if issue.stage not in STAGES:
        raise LinearError(f"{issue.identifier} has no stage label")


async def approve(api_key: str, issue: Issue) -> str:
    check_gate(issue)
    position = STAGES.index(issue.stage) + 1
    if position == len(STAGES):
        raise LinearError("Verify is the last stage. Marking Done is up to you.")
    next_stage = STAGES[position]

    data = await graphql(api_key, TEAM_REFS_QUERY, {"issue": issue.identifier})
    team = data["issue"]["team"]
    states = {node["name"]: node["id"] for node in team["states"]["nodes"]}
    labels = {node["name"]: node["id"] for node in team["labels"]["nodes"]}
    wanted = {
        WORKING_STATUS: states.get(WORKING_STATUS),
        STAGE_PREFIX + issue.stage: labels.get(STAGE_PREFIX + issue.stage),
        STAGE_PREFIX + next_stage: labels.get(STAGE_PREFIX + next_stage),
    }
    missing = [name for name, found in wanted.items() if not found]
    if missing:
        raise LinearError(f"Missing in Linear: {', '.join(missing)}")

    update = {
        "stateId": wanted[WORKING_STATUS],
        "removedLabelIds": [wanted[STAGE_PREFIX + issue.stage]],
        "addedLabelIds": [wanted[STAGE_PREFIX + next_stage]],
    }
    result = await graphql(
        api_key, UPDATE_MUTATION, {"issue": issue.identifier, "input": update}
    )
    if not result["issueUpdate"]["success"]:
        raise LinearError(f"Linear rejected the update for {issue.identifier}")
    return next_stage


async def reject(api_key: str, issue: Issue, comment: str) -> None:
    check_gate(issue)

    data = await graphql(api_key, TEAM_REFS_QUERY, {"issue": issue.identifier})
    states = {
        node["name"]: node["id"] for node in data["issue"]["team"]["states"]["nodes"]
    }
    if WORKING_STATUS not in states:
        raise LinearError(f"Missing in Linear: {WORKING_STATUS}")

    posted = await graphql(
        api_key,
        COMMENT_MUTATION,
        {"input": {"issueId": issue.identifier, "body": comment}},
    )
    if not posted["commentCreate"]["success"]:
        raise LinearError(f"Linear rejected the comment for {issue.identifier}")

    result = await graphql(
        api_key,
        UPDATE_MUTATION,
        {"issue": issue.identifier, "input": {"stateId": states[WORKING_STATUS]}},
    )
    if not result["issueUpdate"]["success"]:
        raise LinearError(
            f"Comment posted, but Linear rejected the status change for {issue.identifier}"
        )


async def fetch_comment_nodes(api_key: str, issue: Issue) -> list[dict]:
    data = await graphql(api_key, COMMENTS_QUERY, {"issue": issue.identifier})
    return sorted(data["issue"]["comments"]["nodes"], key=lambda n: n["createdAt"])


async def fetch_comments(
    api_key: str, issue: Issue, handoffs: bool = True
) -> list[str]:
    nodes = await fetch_comment_nodes(api_key, issue)
    return [
        f"{_author(n)}: {n['body']}"
        for n in nodes
        if handoffs or not n["body"].startswith(HANDOFF_PREFIX)
    ]


async def fetch_latest_handoff(api_key: str, issue: Issue, role: str) -> str | None:
    prefix = f"{HANDOFF_PREFIX}{role}]**"
    for node in reversed(await fetch_comment_nodes(api_key, issue)):
        if node["body"].startswith(prefix):
            return node["body"]
    return None


async def fetch_discussion(api_key: str, issue: Issue) -> tuple[str | None, list[str]]:
    handoff = None
    feedback: list[str] = []
    for node in await fetch_comment_nodes(api_key, issue):
        if node["body"].startswith(HANDOFF_PREFIX):
            handoff, feedback = node["body"], []
        else:
            feedback.append(f"**{_author(node)}:** {node['body']}")
    return handoff, feedback


def _author(node: dict) -> str:
    return (node["user"] or {}).get("name", "bot")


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


async def finish_stage(api_key: str, issue: Issue, role: str, text: str) -> None:
    posted = await graphql(
        api_key,
        COMMENT_MUTATION,
        {
            "input": {
                "issueId": issue.identifier,
                "body": f"{HANDOFF_PREFIX}{role}]**\n\n{text}",
            }
        },
    )
    if not posted["commentCreate"]["success"]:
        raise LinearError(f"Linear rejected the handoff comment for {issue.identifier}")
    await set_status(api_key, issue, GATE_STATUS)
