import asyncio
import fcntl
import os
import re
import shlex
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from buildbananas.core.build_report import (
    CHECKS_LABEL,
    CHECKS_LINE,
    VERDICT_LINE,
    FileChange,
    branch_line,
    changes_table,
    commands_block,
    tree_line,
    tree_of,
    verdict_line,
)

WORKTREES_DIR = ".buildbananas-worktrees"
LOCK_FILE = ".lock"
LOCK_POLL_SECONDS = 0.05
# Git's own test for a binary file: a NUL byte near the start.
BINARY_SNIFF_BYTES = 8000
BRANCH_PREFIX = "bb/"
COMMIT_LINE = re.compile(r"^COMMIT:\s*(.+?)\s*$", re.MULTILINE)
HANDOFF_CHANGED = (
    "The worktree of {identifier} changed since its handoff: press Ctrl-s in its "
    "chat to post the changes, or send it back with x"
)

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


async def main_worktree(folder: str | Path) -> str | None:
    """The repo `folder` is in, even from a task's worktree; None outside a git
    repo, or when the repo is bare and so has no main worktree."""
    try:
        output = await _git(folder, "worktree", "list", "--porcelain", "-z")
    except WorktreeError:
        return None
    # The main worktree's record comes first, and ends at an empty field.
    first = output.split("\0\0", 1)[0].split("\0")
    if "bare" in first or not first[0].startswith("worktree "):
        return None
    return first[0].removeprefix("worktree ")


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
    checks = CHECKS_LINE.findall(agent_text)
    summary = CHECKS_LINE.sub("", COMMIT_LINE.sub("", agent_text)).strip()

    status = (await _git(worktree.path, "status", "--short")).rstrip()
    if not status:
        raise NoChangesError(summary)
    changes = await file_changes(worktree.path)
    files = await _changed_files(worktree)
    tree = await worktree_tree(worktree.path)
    commands = "\n".join(
        [
            f"cd {shlex.quote(str(worktree.path))}",
            "git status",
            "git add " + " ".join(shlex.quote(file) for file in files),
            f"git commit -m {shlex.quote(message)}",
        ]
    )
    checks_line = f"{CHECKS_LABEL} {checks[-1]}\n\n" if checks else ""
    table = f"{changes_table(changes)}\n\n" if changes else ""
    return (
        f"{summary}\n\n"
        f"**Worktree:** `{worktree.path}`\n"
        f"{branch_line(worktree.branch)}\n"
        f"{tree_line(tree)}\n\n"
        f"{checks_line}"
        f"```\n{status}\n```\n\n"
        f"{table}"
        f"{commands_block(commands)}"
    )


async def check_handoff(
    repo: str, identifier: str, handoff: str | None, changed: str = HANDOFF_CHANGED
) -> None:
    """Raise unless the worktree holds exactly the code the handoff describes.

    `changed` says what to do when it does not, with `{identifier}` filled in.
    """
    if handoff is None:
        raise WorktreeError(f"{identifier} has no build handoff to approve")
    tree = tree_of(handoff)
    if tree is None:
        raise WorktreeError(
            f"The handoff on {identifier} has no tree, so its build cannot be checked: "
            "press Ctrl-s in its chat to post a new one"
        )
    path = await asyncio.to_thread(_worktree_path, repo, identifier)
    if not await asyncio.to_thread(_worktree_exists, path):
        raise WorktreeError(
            f"{identifier} has no worktree at {path}, so its build cannot be checked"
        )
    if await worktree_tree(path) != tree:
        raise WorktreeError(changed.format(identifier=identifier))


async def verification_text(worktree: Worktree, agent_text: str, approved: str) -> str:
    """The verifier's handoff. It fails when the agent did not say pass, or when the
    worktree is no longer the `approved` tree: then it checked other code than that.
    """
    verdicts = VERDICT_LINE.findall(agent_text)
    said = verdicts[-1].lower().strip(" .*") if verdicts else None
    checks = CHECKS_LINE.findall(agent_text)
    summary = CHECKS_LINE.sub("", VERDICT_LINE.sub("", agent_text)).strip()
    tree = await worktree_tree(worktree.path)
    problems = []
    if said not in ("pass", "fail"):
        problems.append("The verifier gave no VERDICT line, so this counts as a fail.")
    if tree != approved:
        changes = "\n".join(await changes_between(worktree.path, approved, tree))
        problems.append(
            f"The worktree changed while the verifier ran (tree `{tree}`, approved "
            f"`{approved}`), so it did not check the approved build:\n\n"
            f"```\n{changes}\n```"
        )
    lines = [verdict_line(said == "pass" and not problems), tree_line(tree)]
    if checks:
        lines.append(f"{CHECKS_LABEL} {checks[-1]}")
    return "\n\n".join([summary, "\n".join(lines), *problems])


async def worktree_tree(path: Path) -> str:
    """The git tree of everything in the worktree, as committing all of it would make.

    Built in a throwaway index, so the worktree's own index stays as it was. It
    starts as a copy of that index, whose file stats let git hash only what changed.
    """
    own_index = path / (await _git(path, "rev-parse", "--git-path", "index")).strip()
    with tempfile.TemporaryDirectory() as folder:
        index = Path(folder) / "index"
        env = {"GIT_INDEX_FILE": str(index)}
        try:
            await asyncio.to_thread(shutil.copyfile, own_index, index)
        except OSError:
            await _git(path, "read-tree", "HEAD", env=env)
        await _git(path, "add", "--all", env=env)
        return (await _git(path, "write-tree", env=env)).strip()


async def task_diff(repo: str, identifier: str) -> str | None:
    """What committing all of the task's worktree would change, as a unified diff
    from its HEAD; None while the task has no worktree."""
    path = await asyncio.to_thread(_worktree_path, repo, identifier)
    if not await asyncio.to_thread(_worktree_exists, path):
        return None
    tree = await worktree_tree(path)
    return await _git(path, "diff", "--no-renames", "HEAD", tree)


async def changes_between(path: Path, base: str | None, tree: str) -> list[str]:
    """`M app.py`-style lines from `base` (HEAD when unknown or gone) to `tree`."""
    args = ("diff", "--no-renames", "--name-status", "-z")
    try:
        output = await _git(path, *args, base or "HEAD", tree)
    except WorktreeError:
        # Git prunes a tree nothing points to after a while.
        output = await _git(path, *args, "HEAD", tree)
    tokens = output.split("\0")
    return [
        f"{status} {name}"
        for status, name in zip(tokens[::2], tokens[1::2], strict=False)
    ]


async def file_changes(path: Path) -> list[FileChange]:
    """Lines added and deleted per file since HEAD, new untracked files included."""
    changes = []
    # -z keeps odd paths unquoted; a rename is "added\tdeleted\t" then old and new paths.
    tokens = iter((await _git(path, "diff", "--numstat", "-z", "HEAD")).split("\0"))
    for token in tokens:
        if not token:
            continue
        added, deleted, name = token.split("\t", 2)
        if not name:
            next(tokens, "")
            name = next(tokens, "")
        changes.append(FileChange(name, _count(added), _count(deleted)))
    untracked = await _git(path, "ls-files", "--others", "--exclude-standard", "-z")
    for name in filter(None, untracked.split("\0")):
        added = await asyncio.to_thread(_line_count, path / name)
        changes.append(FileChange(name, added, None if added is None else 0))
    return changes


def _count(text: str) -> int | None:
    return None if text == "-" else int(text)


def _line_count(path: Path) -> int | None:
    """Lines in a new text file; None for a binary or unreadable one."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:BINARY_SNIFF_BYTES]:
        return None
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


async def _changed_files(worktree: Worktree) -> list[str]:
    output = await _git(worktree.path, "status", "--porcelain", "-z")
    return [entry[3:] for entry in output.split("\0") if entry]


async def _git(cwd: str | Path, *args: str, env: dict[str, str] | None = None) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=cwd,
            env={**os.environ, **env} if env else None,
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
