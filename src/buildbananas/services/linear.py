import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import httpx

from buildbananas.core.models import (
    CLOSED_STATUS_TYPES,
    OPERATOR_TAG,
    STAGE_PREFIX,
    Comment,
    Issue,
    gate_problem,
    handoff_tag,
)
from buildbananas.core.workflow import STAGE_NAMES, Workflow, status_problems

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
query Issues($filter: IssueFilter!, $after: String) {{
  issues(first: 100, after: $after, orderBy: createdAt, filter: $filter) {{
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
query ProjectRefs($project: String!, $teams: TeamFilter!) {
  viewer { id }
  projects(first: 2, filter: { name: { eq: $project } }) {
    nodes {
      id
      teams(first: 2, filter: $teams) {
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


async def fetch_issues(api_key: str, project: str, team: str | None) -> list[Issue]:
    """The project's tasks in `team`, or in any team when None; most recently updated first."""
    scope: dict[str, object] = {"project": {"name": {"eq": project}}}
    if team is not None:
        scope["team"] = {"name": {"eq": team}}
    nodes = await _all_nodes(
        api_key, ISSUES_QUERY, {"filter": scope}, lambda data: data["issues"]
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


def check_gate(issue: Issue, workflow: Workflow) -> None:
    problem = gate_problem(issue, workflow)
    if problem:
        raise LinearError(problem)


async def approve(api_key: str, workflow: Workflow, issue: Issue) -> str:
    """Move the task on to its next stage, or past the last one to Done.

    Returns the stage it moved to, or the done status.
    """
    check_gate(issue, workflow)
    next_stage = workflow.next_stage(issue.stage)
    if next_stage is None:
        await set_status(api_key, issue, workflow.done)
        return workflow.done
    update = await _move_to(api_key, workflow, issue, next_stage)
    await _update(api_key, issue, update)
    return next_stage


async def reject(api_key: str, workflow: Workflow, issue: Issue, comment: str) -> str:
    """Send the task back with `comment`; returns the stage it went back to."""
    check_gate(issue, workflow)
    back = workflow.sent_back_to(issue.stage)
    # Before the comment, so a missing status or label writes nothing.
    update = await _move_to(api_key, workflow, issue, back)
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


async def _move_to(
    api_key: str, workflow: Workflow, issue: Issue, stage: str
) -> dict[str, object]:
    """The update that sets In Progress at `stage`, swapping the stage label."""
    data = await graphql(api_key, TEAM_REFS_QUERY, {"issue": issue.identifier})
    team = data["issue"]["team"]
    states = {node["name"]: node["id"] for node in team["states"]["nodes"]}
    labels = {node["name"]: node["id"] for node in team["labels"]["nodes"]}
    working = workflow.working
    wanted = {working: states.get(working)}
    if stage != issue.stage:
        for name in (STAGE_PREFIX + issue.stage, STAGE_PREFIX + stage):
            wanted[name] = labels.get(name)
    missing = [name for name, found in wanted.items() if not found]
    if missing:
        raise LinearError(f"Missing in Linear: {', '.join(missing)}")

    update: dict[str, object] = {"stateId": wanted[working]}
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


async def create_issue(
    api_key: str, workflow: Workflow, title: str, description: str = ""
) -> str:
    """A task at the first stage, in the workflow's team or the project's only team,
    assigned to you; returns its identifier. `description` is markdown."""
    project, team_name = workflow.project, workflow.team
    teams_filter = {"name": {"eq": team_name}} if team_name is not None else {}
    data = await graphql(
        api_key, PROJECT_REFS_QUERY, {"project": project, "teams": teams_filter}
    )
    projects = data["projects"]["nodes"]
    if len(projects) != 1:
        raise LinearError(f"Expected one Linear project named {project}")
    teams = projects[0]["teams"]["nodes"]
    if team_name is not None and not teams:
        raise LinearError(f"{project} is not in the team {team_name}")
    if len(teams) != 1:
        raise LinearError(f"{project} must belong to exactly one team")
    team = teams[0]
    states = {node["name"]: node["id"] for node in team["states"]["nodes"]}
    labels = {node["name"]: node["id"] for node in team["labels"]["nodes"]}
    stage_label = STAGE_PREFIX + workflow.first_stage()
    missing = [
        name
        for name, found in ((workflow.new, states), (stage_label, labels))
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
                "stateId": states[workflow.new],
                "labelIds": [labels[stage_label]],
                "assigneeId": data["viewer"]["id"],
                **({"description": description} if description else {}),
            }
        },
    )
    created = result["issueCreate"]
    if not created["success"] or not created["issue"]:
        raise LinearError(f"Linear rejected the new task: {title}")
    return created["issue"]["identifier"]


async def finish_stage(
    api_key: str, workflow: Workflow, issue: Issue, role: str, text: str
) -> None:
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
    await set_status(api_key, issue, workflow.gate)


async def hand_on(
    api_key: str, workflow: Workflow, issue: Issue, role: str, text: str, stage: str
) -> None:
    """Post the handoff and move the task on to `stage`, In Progress, with no review."""
    # Before the comment, so a missing status or label writes nothing.
    update = await _move_to(api_key, workflow, issue, stage)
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


async def record_stop(
    api_key: str, workflow: Workflow, identifier: str, note: str
) -> None:
    """Leave a trace of a job that ended without a handoff, and free its task.

    Only In Progress goes back: any other status was set after the job started.
    """
    issue = await fetch_issue(api_key, identifier)
    await add_comment(api_key, issue, f"{OPERATOR_TAG} {note}")
    if issue.status == workflow.working:
        await set_status(api_key, issue, workflow.new)


async def add_comment(api_key: str, issue: Issue, body: str) -> None:
    posted = await graphql(
        api_key,
        COMMENT_MUTATION,
        {"input": {"issueId": issue.identifier, "body": body}},
    )
    if not posted["commentCreate"]["success"]:
        raise LinearError(f"Linear rejected the comment for {issue.identifier}")


TEAMS_QUERY = """
query Teams($after: String) {
  teams(first: 50, after: $after) {
    nodes { name key }
    pageInfo { hasNextPage endCursor }
  }
}
"""

# Linear caps a query's complexity, so `:setup` asks about one team at a time.
TEAM_QUERY = """
query Team($team: String!) {
  teams(first: 2, filter: { name: { eq: $team } }) {
    nodes {
      id
      name
      key
      states(first: 100) { nodes { name type position } }
      labels(first: 250) { nodes { name } }
      projects(first: 100) { nodes { name } pageInfo { hasNextPage } }
    }
  }
}
"""

PROJECT_TEAMS_QUERY = """
query ProjectTeams($project: String!) {
  projects(first: 2, filter: { name: { eq: $project } }) {
    nodes { teams(first: 50) { nodes { name } } }
  }
}
"""

LABEL_MUTATION = """
mutation Label($input: IssueLabelCreateInput!) {
  issueLabelCreate(input: $input) { success }
}
"""

PROJECT_MUTATION = """
mutation Project($input: ProjectCreateInput!) {
  projectCreate(input: $input) { success }
}
"""


@dataclass(frozen=True)
class Team:
    id: str
    name: str
    key: str
    # Status name to Linear's status type, in Linear's order.
    states: Mapping[str, str]
    labels: tuple[str, ...]
    # The first 100; `more_projects` when the team has others.
    projects: tuple[str, ...]
    more_projects: bool

    def missing_stage_labels(self, stages: tuple[str, ...] = STAGE_NAMES) -> list[str]:
        return [
            STAGE_PREFIX + stage
            for stage in stages
            if STAGE_PREFIX + stage not in self.labels
        ]


async def fetch_teams(api_key: str) -> list[tuple[str, str]]:
    """Every team you can see: its name and key."""
    nodes = await _all_nodes(api_key, TEAMS_QUERY, {}, lambda data: data["teams"])
    return [(node["name"], node["key"]) for node in nodes]


async def fetch_team(api_key: str, name: str) -> Team:
    data = await graphql(api_key, TEAM_QUERY, {"team": name})
    nodes = data["teams"]["nodes"]
    if len(nodes) != 1:
        raise LinearError(f"Expected one Linear team named {name}, found {len(nodes)}")
    node = nodes[0]
    return Team(
        id=node["id"],
        name=node["name"],
        key=node["key"],
        states={
            state["name"]: state["type"]
            for state in sorted(node["states"]["nodes"], key=lambda s: s["position"])
        },
        labels=tuple(label["name"] for label in node["labels"]["nodes"]),
        projects=tuple(project["name"] for project in node["projects"]["nodes"]),
        more_projects=node["projects"]["pageInfo"]["hasNextPage"],
    )


async def check_workflow(api_key: str, chosen: Workflow) -> Team:
    """Check every name in `chosen` against Linear; returns its team."""
    if chosen.team is None:
        raise LinearError("The config needs a team")
    team = await fetch_team(api_key, chosen.team)
    data = await graphql(api_key, PROJECT_TEAMS_QUERY, {"project": chosen.project})
    projects = data["projects"]["nodes"]
    problems = status_problems(chosen, team.states)
    if len(projects) != 1:
        problems.insert(0, f"expected one project named {chosen.project}")
    elif team.name not in {t["name"] for t in projects[0]["teams"]["nodes"]}:
        problems.insert(0, f"the project {chosen.project} is not in {team.name}")
    if problems:
        raise LinearError("; ".join(problems))
    return team


async def create_stage_labels(api_key: str, team_name: str) -> list[str]:
    """Create the stage labels the team is missing; returns their names."""
    team = await fetch_team(api_key, team_name)
    created: list[str] = []
    for name in team.missing_stage_labels():
        result = await graphql(
            api_key, LABEL_MUTATION, {"input": {"name": name, "teamId": team.id}}
        )
        if not result["issueLabelCreate"]["success"]:
            done = f" after creating {', '.join(created)}" if created else ""
            raise LinearError(f"Linear rejected the label {name}{done}")
        created.append(name)
    return created


async def project_exists(api_key: str, name: str) -> bool:
    data = await graphql(api_key, PROJECT_TEAMS_QUERY, {"project": name})
    return bool(data["projects"]["nodes"])


async def create_project(api_key: str, team_name: str, name: str) -> None:
    """Create a project in the team. The config finds a project by its name, so a
    name already taken anywhere is refused."""
    if not name:
        raise LinearError("The project needs a name")
    team = await fetch_team(api_key, team_name)
    if await project_exists(api_key, name):
        raise LinearError(f"A project named {name} already exists")
    result = await graphql(
        api_key, PROJECT_MUTATION, {"input": {"name": name, "teamIds": [team.id]}}
    )
    if not result["projectCreate"]["success"]:
        raise LinearError(f"Linear rejected the project {name}")
