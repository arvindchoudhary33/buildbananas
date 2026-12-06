"""Run one stage of a task: the agent, then the handoff to Linear.

No Textual import, so the TUI and the detached job share it.
"""

from collections.abc import Awaitable, Callable

from buildbananas.core.models import WORKING_STATUS, Comment, Issue, latest_handoff
from buildbananas.services.linear import LinearError, finish_stage, set_status
from buildbananas.services.runner import (
    AgentResult,
    Inbox,
    OnEvent,
    build_build_prompt,
    build_design_prompt,
    run_build,
    run_design,
)
from buildbananas.services.worktree import ensure_worktree, handoff_text

LoadComments = Callable[[Issue], Awaitable[list[Comment]]]


async def run_stage(
    api_key: str,
    repo: str,
    issue: Issue,
    load_comments: LoadComments,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
) -> AgentResult:
    role = "builder" if issue.stage == "build" else "designer"
    stage = build_stage if role == "builder" else design_stage
    result = await stage(api_key, repo, issue, load_comments, on_event, inbox)
    await finish_stage(api_key, issue, role, result.text)
    return result


async def design_stage(
    api_key: str,
    repo: str,
    issue: Issue,
    load_comments: LoadComments,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
) -> AgentResult:
    comments = await load_comments(issue)
    await mark_working(api_key, issue)
    return await run_design(
        repo, build_design_prompt(issue, comments), on_event, inbox, issue.identifier
    )


async def build_stage(
    api_key: str,
    repo: str,
    issue: Issue,
    load_comments: LoadComments,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
) -> AgentResult:
    comments = await load_comments(issue)
    design = latest_handoff(comments, "designer")
    if not design:
        raise LinearError(f"{issue.identifier} has no design comment to build from")
    feedback = [c for c in comments if not c.is_handoff]
    await mark_working(api_key, issue)
    worktree = await ensure_worktree(repo, issue.identifier)
    result = await run_build(
        str(worktree.path),
        build_build_prompt(issue, feedback, design),
        on_event,
        inbox,
        issue.identifier,
    )
    return AgentResult(await handoff_text(worktree, result.text), result.cost_usd)


async def mark_working(api_key: str, issue: Issue) -> None:
    if issue.status != WORKING_STATUS:
        await set_status(api_key, issue, WORKING_STATUS)
