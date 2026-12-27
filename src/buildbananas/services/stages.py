"""Run one stage of a task: the agent, then the handoff to Linear. A stage that
needs no review runs the next one straight away (`RUNS_ON`).

No Textual import, so the TUI and the detached job share it.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace

from buildbananas.core.build_report import tree_of
from buildbananas.core.models import (
    STAGE_PREFIX,
    Comment,
    Issue,
    latest_handoff,
    role_of,
)
from buildbananas.core.workflow import Workflow
from buildbananas.services.guides import read_guide
from buildbananas.services.linear import (
    LinearError,
    finish_stage,
    hand_on,
    set_status,
)
from buildbananas.services.runner import (
    AgentResult,
    Inbox,
    OnEvent,
    build_build_prompt,
    build_design_prompt,
    build_verify_prompt,
    run_build,
    run_design,
    run_verify,
)
from buildbananas.services.worktree import (
    check_handoff,
    ensure_worktree,
    handoff_text,
    verification_text,
)

BUILD_CHANGED = (
    "The worktree of {identifier} changed since its build was handed off, so the "
    "verifier would not check that code"
)

LoadComments = Callable[[Issue], Awaitable[list[Comment]]]
# A fresh reader of the user's messages for each stage the job runs.
Inboxes = Callable[[], Inbox]


async def run_stage(
    api_key: str,
    workflow: Workflow,
    repo: str,
    issue: Issue,
    load_comments: LoadComments,
    on_event: OnEvent | None = None,
    inboxes: Inboxes | None = None,
    on_next: Callable[[str], None] | None = None,
) -> AgentResult:
    """Run the task's stage and hand off; `on_next` hears of each stage run after it.

    Returns the last stage's result, with what every stage cost.
    """
    stage = STAGE_RUNNERS.get(issue.stage, design_stage)
    inbox = inboxes() if inboxes else None
    result = await stage(api_key, workflow, repo, issue, load_comments, on_event, inbox)
    role = role_of(issue.stage)
    next_stage = workflow.runs_on(issue.stage)
    if next_stage is None:
        await finish_stage(api_key, workflow, issue, role, result.text)
        return result
    if on_next:
        on_next(next_stage)
    await hand_on(api_key, workflow, issue, role, result.text, next_stage)
    following = await run_stage(
        api_key,
        workflow,
        repo,
        moved(issue, workflow, next_stage),
        load_comments,
        on_event,
        inboxes,
        on_next,
    )
    return AgentResult(following.text, result.cost_usd + following.cost_usd)


def moved(issue: Issue, workflow: Workflow, stage: str) -> Issue:
    """The task as `hand_on` left it in Linear."""
    labels = tuple(
        label for label in issue.labels if not label.startswith(STAGE_PREFIX)
    )
    return replace(
        issue, status=workflow.working, labels=(STAGE_PREFIX + stage, *labels)
    )


async def design_stage(
    api_key: str,
    workflow: Workflow,
    repo: str,
    issue: Issue,
    load_comments: LoadComments,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
) -> AgentResult:
    comments = await load_comments(issue)
    guide = await asyncio.to_thread(read_guide, repo, "designer")
    await mark_working(api_key, workflow, issue)
    return await run_design(
        repo,
        build_design_prompt(issue, comments, guide),
        on_event,
        inbox,
        issue.identifier,
    )


async def build_stage(
    api_key: str,
    workflow: Workflow,
    repo: str,
    issue: Issue,
    load_comments: LoadComments,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
) -> AgentResult:
    comments = await load_comments(issue)
    design = latest_handoff(comments, "designer")
    if not design and "design" in workflow.stages:
        raise LinearError(f"{issue.identifier} has no design comment to build from")
    feedback = [c for c in comments if c.is_feedback]
    # From the repo, not the worktree: your latest guide, committed or not.
    guide = await asyncio.to_thread(read_guide, repo, "builder")
    await mark_working(api_key, workflow, issue)
    worktree = await ensure_worktree(repo, issue.identifier)
    result = await run_build(
        str(worktree.path),
        build_build_prompt(issue, feedback, design, guide),
        on_event,
        inbox,
        issue.identifier,
    )
    return AgentResult(await handoff_text(worktree, result.text), result.cost_usd)


async def verify_stage(
    api_key: str,
    workflow: Workflow,
    repo: str,
    issue: Issue,
    load_comments: LoadComments,
    on_event: OnEvent | None = None,
    inbox: Inbox | None = None,
) -> AgentResult:
    comments = await load_comments(issue)
    design = latest_handoff(comments, "designer")
    build = latest_handoff(comments, "builder")
    needs_design = "design" in workflow.stages
    if (needs_design and not design) or not build:
        what = "design and build" if needs_design else "build"
        raise LinearError(f"{issue.identifier} has no {what} to verify")
    await check_handoff(repo, issue.identifier, build, BUILD_CHANGED)
    approved = tree_of(build)
    assert approved is not None
    feedback = [c for c in comments if c.is_feedback]
    guide = await asyncio.to_thread(read_guide, repo, "verifier")
    await mark_working(api_key, workflow, issue)
    worktree = await ensure_worktree(repo, issue.identifier)
    result = await run_verify(
        str(worktree.path),
        build_verify_prompt(issue, feedback, design, build, guide),
        on_event,
        inbox,
        issue.identifier,
    )
    text = await verification_text(worktree, result.text, approved)
    return AgentResult(text, result.cost_usd)


STAGE_RUNNERS = {"design": design_stage, "build": build_stage, "verify": verify_stage}


async def mark_working(api_key: str, workflow: Workflow, issue: Issue) -> None:
    if issue.status != workflow.working:
        await set_status(api_key, issue, workflow.working)
