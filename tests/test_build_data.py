"""The data behind the build and running cards: checks, changed files and recent tool calls."""

import json
import subprocess
from pathlib import Path

import pytest
from conftest import issue

from buildbananas.core.build_report import (
    Check,
    FileChange,
    branch_line,
    branch_of,
    changes_of,
    changes_table,
    checks_of,
    commands_block,
    commands_of,
    parse_checks,
    tree_line,
    tree_of,
    verdict_line,
    verdict_of,
)
from buildbananas.core.jobs import Activity, JobState, activity
from buildbananas.services import jobs as jobs_module
from buildbananas.services.worktree import (
    Worktree,
    WorktreeError,
    changes_between,
    check_handoff,
    ensure_worktree,
    file_changes,
    handoff_text,
    main_worktree,
    verification_text,
    worktree_tree,
)
from buildbananas.state import job_files


def test_checks_say_ok_or_fail_last() -> None:
    assert parse_checks("ruff check ok; ruff format FAIL; pytest 3 passed; mypy") == (
        Check("ruff check", True),
        Check("ruff format", False),
        Check("pytest 3", True),
        Check("mypy", None),
    )
    assert parse_checks("  ;  ") == ()
    assert checks_of("x\n**Checks:** a ok\n**Checks:** b fail\n") == (
        Check("b", False),
    )
    assert checks_of("no checks here") == ()


def test_the_changes_table_reads_back() -> None:
    changes = [FileChange("ui/app.py", 22, 3), FileChange("logo.png", None, None)]
    assert changes_of(f"Summary\n\n{changes_table(changes)}\n\nmore") == tuple(changes)
    assert changes_of("no table") == ()


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def repo_with_changes(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    (tmp_path / "kept.py").write_text("a\nb\nc\n")
    (tmp_path / "old name.py").write_text("x\n" * 20)
    (tmp_path / "ignored.log").write_text("noise\n")
    (tmp_path / ".gitignore").write_text("*.log\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "start")
    (tmp_path / "kept.py").write_text("a\nB\nc\nd\n")
    git(tmp_path, "mv", "old name.py", "new name.py")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "new.py").write_text("one\ntwo")
    (tmp_path / "blob.bin").write_bytes(b"\0\1\2")
    return tmp_path


async def test_the_repo_is_the_main_worktree_even_from_a_task_worktree(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "commit", "-q", "--allow-empty", "-m", "start")
    worktree = await ensure_worktree(str(repo), "PRE-1")

    assert await main_worktree(repo / "src") == str(repo)
    assert await main_worktree(worktree.path) == str(repo)
    assert await main_worktree(tmp_path) is None


async def test_a_job_is_told_its_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    async def run(*args: str, env=None) -> tuple[int, str, str]:
        calls.append(args)
        return 0, "inactive\n" if args[0] == "systemctl" else "", ""

    async def no_warning() -> None:
        return None

    monkeypatch.setattr(jobs_module, "_run", run)
    monkeypatch.setattr(jobs_module, "_linger_warning", no_warning)

    await jobs_module.start_job(
        tmp_path, "/work/payments", issue(1, "Fix it", "build"), env={"PATH": "/bin"}
    )

    started = next(call for call in calls if call[0] == "systemd-run")
    assert "--setenv=BUILDBANANAS_REPO=/work/payments" in started
    assert "--setenv=PATH" in started


async def test_file_changes_count_lines_and_new_files(tmp_path: Path) -> None:
    changes = await file_changes(repo_with_changes(tmp_path))
    assert sorted(changes, key=lambda c: c.path) == [
        FileChange("blob.bin", None, None),
        FileChange("kept.py", 2, 1),
        FileChange("new name.py", 0, 0),
        FileChange("pkg/new.py", 2, 0),
    ]


async def test_the_build_handoff_carries_checks_and_changes(tmp_path: Path) -> None:
    repo = repo_with_changes(tmp_path)
    text = await handoff_text(
        Worktree(repo, "bb/PRE-1"),
        "Changed things.\nCHECKS: ruff check ok; ruff format ok\nCOMMIT: feat: x",
    )
    assert text.startswith("Changed things.\n\n**Worktree:**")
    assert "CHECKS:" not in text and "COMMIT:" not in text
    assert checks_of(text) == (Check("ruff check", True), Check("ruff format", True))
    assert FileChange("kept.py", 2, 1) in changes_of(text)
    assert "git commit -m 'feat: x'" in text
    assert branch_of(text) == "bb/PRE-1"
    commands = commands_of(text)
    assert commands is not None
    assert commands.startswith(f"cd {repo}\ngit status\ngit add ")
    assert commands.endswith("\ngit commit -m 'feat: x'")


async def test_the_tree_is_what_committing_the_handoff_makes(tmp_path: Path) -> None:
    repo = repo_with_changes(tmp_path)
    staged = git(repo, "diff", "--cached", "--name-status")
    text = await handoff_text(Worktree(repo, "bb/PRE-1"), "Changed things.")
    assert git(repo, "diff", "--cached", "--name-status") == staged
    git(repo, "add", "--all")
    git(repo, "commit", "-q", "-m", "build")
    assert tree_of(text) == git(repo, "rev-parse", "HEAD^{tree}").strip()


async def test_an_edit_after_the_handoff_changes_the_tree(tmp_path: Path) -> None:
    repo = repo_with_changes(tmp_path)
    before = await worktree_tree(repo)
    assert await worktree_tree(repo) == before
    (repo / "kept.py").write_text("a\nX\nc\nd\n")
    edited = await worktree_tree(repo)
    assert edited != before
    (repo / "extra.py").write_text("x = 1\n")
    added = await worktree_tree(repo)
    assert added not in (before, edited)
    (repo / "more.log").write_text("ignored\n")
    assert await worktree_tree(repo) == added


async def test_the_tree_does_not_need_the_worktree_index(tmp_path: Path) -> None:
    repo = repo_with_changes(tmp_path)
    tree = await worktree_tree(repo)
    (repo / ".git" / "index").unlink()
    assert await worktree_tree(repo) == tree


async def test_approve_checks_the_worktree_against_the_handoff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "app.py").write_text("v1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "start")
    worktree = await ensure_worktree(str(repo), "PRE-1")
    (worktree.path / "app.py").write_text("v2\n")
    handoff = await handoff_text(worktree, "Built it.")
    await check_handoff(str(repo), "PRE-1", handoff)
    (worktree.path / "app.py").write_text("v3\n")
    with pytest.raises(WorktreeError, match="changed since its handoff"):
        await check_handoff(str(repo), "PRE-1", handoff)
    (worktree.path / "app.py").write_text("v2\n")
    await check_handoff(str(repo), "PRE-1", handoff)
    with pytest.raises(WorktreeError, match="has no tree"):
        await check_handoff(str(repo), "PRE-1", "**[builder]**\n\nBuilt it.")
    with pytest.raises(WorktreeError, match="no build handoff"):
        await check_handoff(str(repo), "PRE-1", None)
    with pytest.raises(WorktreeError, match="no worktree"):
        await check_handoff(str(repo), "PRE-2", handoff)


async def test_a_custom_message_says_what_to_do_when_the_worktree_changed(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "app.py").write_text("v1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "start")
    worktree = await ensure_worktree(str(repo), "PRE-1")
    (worktree.path / "app.py").write_text("v2\n")
    handoff = await handoff_text(worktree, "Built it.")
    (worktree.path / "app.py").write_text("v3\n")
    with pytest.raises(WorktreeError, match=r"^PRE-1 moved on$"):
        await check_handoff(str(repo), "PRE-1", handoff, "{identifier} moved on")


def test_the_verdict_reads_back() -> None:
    assert verdict_of(f"Fine.\n\n{verdict_line(True)}") is True
    assert verdict_of(f"{verdict_line(True)}\n{verdict_line(False)}") is False
    assert verdict_of("**Verdict:** maybe") is None
    assert verdict_of("no verdict") is None


async def test_a_verification_passes_when_the_verifier_says_pass(
    tmp_path: Path,
) -> None:
    repo = repo_with_changes(tmp_path)
    approved = await worktree_tree(repo)
    text = await verification_text(
        Worktree(repo, "bb/PRE-1"),
        "All good.\nCHECKS: ruff check ok; pytest ok\nVERDICT: pass",
        approved,
    )
    assert text == (
        f"All good.\n\n{verdict_line(True)}\n{tree_line(approved)}\n"
        "**Checks:** ruff check ok; pytest ok"
    )
    assert verdict_of(text) is True
    assert tree_of(text) == approved
    assert checks_of(text) == (Check("ruff check", True), Check("pytest", True))


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        ("A bug in kept.py.\nVERDICT: fail", None),
        ("Looks fine.", "The verifier gave no VERDICT line"),
        ("Looks fine.\nVERDICT: probably", "The verifier gave no VERDICT line"),
    ],
)
async def test_a_verification_fails_unless_it_says_pass(
    tmp_path: Path, reply: str, why: str | None
) -> None:
    repo = repo_with_changes(tmp_path)
    approved = await worktree_tree(repo)
    text = await verification_text(Worktree(repo, "bb/PRE-1"), reply, approved)
    assert verdict_of(text) is False
    assert "VERDICT:" not in text
    assert (why in text) if why else text.endswith(tree_line(approved))


async def test_a_verifier_that_changed_the_worktree_fails(tmp_path: Path) -> None:
    repo = repo_with_changes(tmp_path)
    approved = await worktree_tree(repo)
    (repo / "kept.py").write_text("formatted\n")
    text = await verification_text(
        Worktree(repo, "bb/PRE-1"), "All good.\nVERDICT: pass", approved
    )
    tree = await worktree_tree(repo)
    assert verdict_of(text) is False
    assert tree_of(text) == tree
    assert f"tree `{tree}`, approved `{approved}`" in text
    assert text.endswith("```\nM kept.py\n```")


async def test_changes_between_list_what_moved_since_the_handoff(
    tmp_path: Path,
) -> None:
    repo = repo_with_changes(tmp_path)
    handed_off = await worktree_tree(repo)
    (repo / "kept.py").write_text("changed in chat\n")
    (repo / "extra.py").write_text("x = 1\n")
    (repo / "pkg" / "new.py").unlink()
    tree = await worktree_tree(repo)
    assert await changes_between(repo, handed_off, tree) == [
        "A extra.py",
        "M kept.py",
        "D pkg/new.py",
    ]
    since_head = await changes_between(repo, None, tree)
    assert "D old name.py" in since_head and "A new name.py" in since_head
    assert await changes_between(repo, "0" * 40, tree) == since_head


def test_the_branch_and_commit_commands_read_back() -> None:
    handoff = (
        f"Did it.\n\n{branch_line('bb/PRE-2')}\n{tree_line('4b825dc6')}\n\n"
        "```\n M a.py\n```\n\n"
        f"{commands_block('git add a.py\ngit commit -m fix')}"
    )
    assert branch_of(handoff) == "bb/PRE-2"
    assert tree_of(handoff) == "4b825dc6"
    assert tree_of("Summary only") is None
    assert commands_of(handoff) == "git add a.py\ngit commit -m fix"
    assert branch_of("Summary only") is None
    assert commands_of("```\n M a.py\n```") is None


def event(at: float, *tools: tuple[str, str]) -> str:
    content = [{"type": "tool_use", "name": n, "input": i} for n, i in tools]
    return json.dumps({"at": at, "type": "assistant", "content": content})


def test_activity_is_the_latest_tool_calls_first() -> None:
    lines = [
        event(1.0, ("Read", "a.py")),
        "not json",
        json.dumps({"at": 2.0, "type": "user", "tool_results": 1}),
        event(3.0, ("Grep", "x"), ("Edit", "b.py")),
        json.dumps({"at": 4.0, "type": "assistant", "content": [{"type": "text"}]}),
    ]
    assert activity(lines, limit=2) == (
        Activity("Edit", "b.py", 3.0),
        Activity("Grep", "x", 3.0),
    )
    assert activity([]) == ()


def write_events(root: Path, identifier: str, lines: list[str]) -> Path:
    path = job_files.job_folder(root, identifier) / job_files.EVENTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


def test_the_event_tail_drops_a_cut_line(tmp_path: Path, monkeypatch) -> None:
    lines = [event(float(n), ("Read", f"{n}.py")) for n in range(10)]
    write_events(tmp_path, "PRE-1", lines)
    assert job_files.load_event_tail(tmp_path, "PRE-1") == lines
    monkeypatch.setattr(job_files, "EVENTS_TAIL_BYTES", len(lines[-1]) * 2)
    assert job_files.load_event_tail(tmp_path, "PRE-1") == lines[-1:]
    assert job_files.load_event_tail(tmp_path, "PRE-2") == []


async def test_read_jobs_adds_what_a_job_did_last(tmp_path: Path) -> None:
    state = JobState("PRE-1", "build", "failed", 1, 0.0, error="died")
    job_files.save_state(tmp_path, state)
    path = write_events(tmp_path, "PRE-1", [event(5.0, ("Bash", "uv run pytest"))])
    jobs = await jobs_module.read_jobs(tmp_path, 10)
    assert jobs["PRE-1"].activity == (Activity("Bash", "uv run pytest", 5.0),)
    with path.open("a") as events:
        events.write(event(6.0, ("Edit", "a.py")) + "\n")
    jobs = await jobs_module.read_jobs(tmp_path, 10)
    assert jobs["PRE-1"].activity[0] == Activity("Edit", "a.py", 6.0)
