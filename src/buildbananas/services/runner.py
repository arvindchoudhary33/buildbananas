import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass

from buildbananas.core.models import Comment, Issue

MAX_CONCURRENT_AGENTS = 3
MAX_BUDGET_USD = "2"
BUILD_BUDGET_USD = "5"
DESIGN_TOOLS = "Read,Grep,Glob"
BUILD_TOOLS = "Read,Grep,Glob,Edit,Write,Bash"
BUILD_ALLOWED = (
    "Edit",
    "Write",
    "Bash(git status *)",
    "Bash(git diff *)",
    "Bash(git log *)",
    "Bash(uvx ruff *)",
)

DESIGN_BRIEF = """You are the designer in a staged workflow. A builder will implement your design later, so do not write code.
Read the repository (read-only) and write a design for the task below in markdown with these sections:
## Approach
## Files to change
## Risks
## Open questions
Be specific: name real files and functions you found. Keep it short. Reply with the design only."""


BUILD_BRIEF = """You are the builder in a staged workflow. Implement the approved design below in the current directory, which is a git worktree for this task.
- Stay inside the current directory. Do not touch files outside it.
- Follow the repository's existing conventions and build only what the design asks for.
- Before you finish, run the checks you are allowed to run (uvx ruff check ., uvx ruff format --check .) and fix what they report.
- Do not commit, push or switch branches. The user commits.
- If the design is unclear, make the smallest sensible choice and say so in your summary.
Reply with a short summary of what you changed and how you checked it. End with one last line in this form, with a real commit subject:
COMMIT: feat(build): run the build stage in a git worktree"""


class AgentError(Exception):
    pass


@dataclass(frozen=True)
class AgentResult:
    text: str
    cost_usd: float


def _discussion(comments: Sequence[Comment]) -> str:
    return "\n\n".join(f"{c.author}: {c.body}" for c in comments) or "(none)"


def build_design_prompt(issue: Issue, comments: Sequence[Comment]) -> str:
    discussion = _discussion(comments)
    return (
        f"{DESIGN_BRIEF}\n\n"
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}\n\n"
        f"# Earlier comments, oldest first (the latest may be feedback to address)\n\n"
        f"{discussion}"
    )


def build_build_prompt(issue: Issue, comments: Sequence[Comment], design: str) -> str:
    discussion = _discussion(comments)
    return (
        f"{BUILD_BRIEF}\n\n"
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}\n\n"
        f"# Approved design\n\n"
        f"{design}\n\n"
        f"# Comments, oldest first (the latest may be feedback to address)\n\n"
        f"{discussion}"
    )


async def run_design(repo: str, prompt: str) -> AgentResult:
    return await _run(repo, prompt, DESIGN_TOOLS, MAX_BUDGET_USD, ())


async def run_build(worktree: str, prompt: str) -> AgentResult:
    return await _run(worktree, prompt, BUILD_TOOLS, BUILD_BUDGET_USD, BUILD_ALLOWED)


async def _run(
    cwd: str, prompt: str, tools: str, budget: str, allowed: tuple[str, ...]
) -> AgentResult:
    try:
        process = await _start(cwd, prompt, tools, budget, allowed)
    except OSError as error:
        raise AgentError(f"Could not start claude in {cwd}: {error}") from error
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        process.kill()
        await process.wait()
        raise

    try:
        output = json.loads(stdout)
    except ValueError:
        detail = stderr.decode(errors="replace").strip()[-300:]
        raise AgentError(f"claude exited {process.returncode}: {detail}") from None

    if process.returncode != 0 or output.get("is_error"):
        raise AgentError(output.get("result") or f"claude exited {process.returncode}")
    text = (output.get("result") or "").strip()
    if not text:
        raise AgentError("The agent returned an empty result")
    return AgentResult(text=text, cost_usd=output.get("total_cost_usd", 0.0))


async def _start(
    cwd: str, prompt: str, tools: str, budget: str, allowed: tuple[str, ...]
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        "claude",
        "-p",
        prompt,
        "--restricted",
        "--tools",
        tools,
        *(("--allowedTools", ",".join(allowed)) if allowed else ()),
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--max-budget-usd",
        budget,
        "--output-format",
        "json",
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
