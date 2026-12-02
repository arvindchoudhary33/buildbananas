import asyncio
import json
from dataclasses import dataclass

from buildbananas.linear import Issue

MAX_CONCURRENT_AGENTS = 3
MAX_BUDGET_USD = "2"
DESIGN_TOOLS = "Read,Grep,Glob"

DESIGN_BRIEF = """You are the designer in a staged workflow. A builder will implement your design later, so do not write code.
Read the repository (read-only) and write a design for the task below in markdown with these sections:
## Approach
## Files to change
## Risks
## Open questions
Be specific: name real files and functions you found. Keep it short. Reply with the design only."""


class AgentError(Exception):
    pass


@dataclass(frozen=True)
class AgentResult:
    text: str
    cost_usd: float


def build_design_prompt(issue: Issue, comments: list[str]) -> str:
    discussion = "\n\n".join(comments) or "(none)"
    return (
        f"{DESIGN_BRIEF}\n\n"
        f"# Task {issue.identifier}: {issue.title}\n\n"
        f"{issue.description or '(no description)'}\n\n"
        f"# Earlier comments, oldest first (the latest may be feedback to address)\n\n"
        f"{discussion}"
    )


async def run_design(repo: str, prompt: str) -> AgentResult:
    try:
        process = await _start(repo, prompt)
    except OSError as error:
        raise AgentError(f"Could not start claude in {repo}: {error}") from error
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
        raise AgentError("The agent returned an empty design")
    return AgentResult(text=text, cost_usd=output.get("total_cost_usd", 0.0))


async def _start(repo: str, prompt: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        "claude",
        "-p",
        prompt,
        "--restricted",
        "--tools",
        DESIGN_TOOLS,
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--max-budget-usd",
        MAX_BUDGET_USD,
        "--output-format",
        "json",
        cwd=repo,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
