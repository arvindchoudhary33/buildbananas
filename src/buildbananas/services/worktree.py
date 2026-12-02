import asyncio
import fcntl
import os
import re
import shlex
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

WORKTREES_DIR = ".buildbananas-worktrees"
LOCK_FILE = ".lock"
LOCK_POLL_SECONDS = 0.05
BRANCH_PREFIX = "bb/"
COMMIT_LINE = re.compile(r"^COMMIT:\s*(.+?)\s*$", re.MULTILINE)

# `git worktree add` takes a repo-wide lock and fails when two run at once.
_git_lock = asyncio.Lock()


class WorktreeError(Exception):
    pass


class NoChangesError(WorktreeError):
    def __init__(self, summary: str) -> None:
        super().__init__("no changes")
        self.summary = summary


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str


async def ensure_worktree(repo: str, identifier: str) -> Worktree:
    branch = f"{BRANCH_PREFIX}{identifier}"
    path = await asyncio.to_thread(_worktree_path, repo, identifier)
    async with _worktrees_lock(path.parent):
        if await asyncio.to_thread(_worktree_exists, path):
            return Worktree(path, branch)
        await _git(repo, "worktree", "prune")
        if await _git(repo, "branch", "--list", branch):
            await _git(repo, "worktree", "add", str(path), branch)
        else:
            await _git(repo, "worktree", "add", "-b", branch, str(path), "HEAD")
    return Worktree(path, branch)


@asynccontextmanager
async def _worktrees_lock(folder: Path) -> AsyncIterator[None]:
    # Jobs run in separate processes, so the asyncio lock alone lets two of them
    # check for the same worktree and both run `git worktree add`. Polling with
    # LOCK_NB keeps the wait cancellable; the kernel releases the lock if a
    # process dies holding it.
    async with _git_lock:
        descriptor = await asyncio.to_thread(_open_lock_file, folder)
        try:
            while not _try_lock(descriptor):  # noqa: ASYNC110
                await asyncio.sleep(LOCK_POLL_SECONDS)
            yield
        finally:
            os.close(descriptor)


def _open_lock_file(folder: Path) -> int:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        return os.open(folder / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as error:
        raise WorktreeError(
            f"Could not open the worktree lock in {folder}: {error}"
        ) from error


def _try_lock(descriptor: int) -> bool:
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _worktree_path(repo: str, identifier: str) -> Path:
    return Path(repo).resolve().parent / WORKTREES_DIR / identifier


def _worktree_exists(path: Path) -> bool:
    if not path.exists():
        return False
    if not (path / ".git").exists():
        raise WorktreeError(f"{path} exists but is not a git worktree")
    return True


async def handoff_text(worktree: Worktree, agent_text: str) -> str:
    commit_messages = COMMIT_LINE.findall(agent_text)
    message = commit_messages[-1] if commit_messages else "<type: summary>"
    summary = COMMIT_LINE.sub("", agent_text).strip()

    status = (await _git(worktree.path, "status", "--short")).rstrip()
    if not status:
        raise NoChangesError(summary)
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
