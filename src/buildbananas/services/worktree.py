import asyncio
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

WORKTREES_DIR = ".buildbananas-worktrees"
BRANCH_PREFIX = "bb/"
COMMIT_LINE = re.compile(r"^COMMIT:\s*(.+?)\s*$", re.MULTILINE)

# `git worktree add` takes a repo-wide lock and fails when two run at once.
_git_lock = asyncio.Lock()


class WorktreeError(Exception):
    pass


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str


async def ensure_worktree(repo: str, identifier: str) -> Worktree:
    branch = f"{BRANCH_PREFIX}{identifier}"
    path = await asyncio.to_thread(_worktree_path, repo, identifier)
    async with _git_lock:
        if await asyncio.to_thread(_prepare_worktree_dir, path):
            return Worktree(path, branch)
        await _git(repo, "worktree", "prune")
        if await _git(repo, "branch", "--list", branch):
            await _git(repo, "worktree", "add", str(path), branch)
        else:
            await _git(repo, "worktree", "add", "-b", branch, str(path), "HEAD")
    return Worktree(path, branch)


def _worktree_path(repo: str, identifier: str) -> Path:
    return Path(repo).resolve().parent / WORKTREES_DIR / identifier


def _prepare_worktree_dir(path: Path) -> bool:
    """Return True if the worktree already exists, else create its parent."""
    if path.exists():
        if not (path / ".git").exists():
            raise WorktreeError(f"{path} exists but is not a git worktree")
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    return False


async def handoff_text(worktree: Worktree, agent_text: str) -> str:
    commit_messages = COMMIT_LINE.findall(agent_text)
    message = commit_messages[-1] if commit_messages else "<type: summary>"
    summary = COMMIT_LINE.sub("", agent_text).strip()

    status = (await _git(worktree.path, "status", "--short")).rstrip()
    if not status:
        return f"{summary}\n\nNo files changed in `{worktree.path}`."
    stat = (await _git(worktree.path, "diff", "--stat", "HEAD")).rstrip()
    files = await _changed_files(worktree)
    commands = "\n".join(
        [
            f"cd {shlex.quote(str(worktree.path))}",
            "git status",
            "git add " + " ".join(shlex.quote(file) for file in files),
            f"git commit -m {shlex.quote(message)}",
        ]
    )
    stat_block = f"```\n{stat}\n```\n\n" if stat else ""
    return (
        f"{summary}\n\n"
        f"**Worktree:** `{worktree.path}`\n"
        f"**Branch:** `{worktree.branch}`\n\n"
        f"```\n{status}\n```\n\n"
        f"{stat_block}"
        f"```fish\n{commands}\n```"
    )


async def _changed_files(worktree: Worktree) -> list[str]:
    output = await _git(worktree.path, "status", "--porcelain", "-z")
    return [entry[3:] for entry in output.split("\0") if entry]


async def _git(cwd: str | Path, *args: str) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        raise WorktreeError(f"Could not run git in {cwd}: {error}") from error
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()
        raise WorktreeError(f"git {args[0]} failed in {cwd}: {detail}")
    return stdout.decode(errors="replace")
