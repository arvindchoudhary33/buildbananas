"""The verify stage: the verifier checks exactly the approved build, in its worktree."""

import asyncio
import subprocess
from pathlib import Path

import pytest
from conftest import issue, job

from buildbananas.core.build_report import tree_line, tree_of, verdict_of
from buildbananas.core.jobs import superseded
from buildbananas.core.models import Comment, Issue
from buildbananas.core.workflow import Workflow
from buildbananas.services import stages
from buildbananas.services.guides import write_guide
from buildbananas.services.linear import LinearError
from buildbananas.services.runner import AgentResult, build_design_prompt
from buildbananas.services.worktree import (
    WorktreeError,
    ensure_worktree,
    handoff_text,
)

VERIFY = issue(1, "Add a setup screen", "verify", "In Progress", "started")


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


async def built(tmp_path: Path) -> tuple[Path, Path, list[Comment]]:
    """A repo whose PRE-1 worktree holds the approved build, and its comments."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "app.py").write_text("v1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "start")
    worktree = await ensure_worktree(str(repo), "PRE-1")
    (worktree.path / "app.py").write_text("v2\n")
    build = await handoff_text(worktree, "Built it.\nCOMMIT: feat: setup")
    comments = [
        Comment("bot", "**[designer]**\n\n## Approach\nA screen.", "1"),
        Comment("bot", f"**[builder]**\n\n{build}", "2"),
        Comment("arvind", "Mind the empty state.", "3"),
        Comment("bot", "**[operator]** The builder stopped.", "4"),
    ]
    return repo, worktree.path, comments


def fake_verifier(
    monkeypatch: pytest.MonkeyPatch, reply: str, edit: Path | None = None
) -> tuple[list[tuple[str, str]], list[str]]:
    """The verifier answers `reply`, after writing to `edit` when given."""
    runs: list[tuple[str, str]] = []
    statuses: list[str] = []

    async def run_verify(worktree, prompt, on_event, inbox, identifier) -> AgentResult:
        runs.append((worktree, prompt))
        if edit:
            await asyncio.to_thread(edit.write_text, "reformatted\n")
        return AgentResult(reply, 0.5)

    async def set_status(api_key: str, task: Issue, status: str) -> None:
        statuses.append(status)

    monkeypatch.setattr(stages, "run_verify", run_verify)
    monkeypatch.setattr(stages, "set_status", set_status)
    return runs, statuses


async def test_the_verifier_runs_in_the_worktree_and_hands_off_its_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, comments = await built(tmp_path)
    approved = tree_of(comments[1].body)
    runs, statuses = fake_verifier(
        monkeypatch, "Checked it.\nCHECKS: pytest ok\nVERDICT: pass"
    )

    async def load(_: Issue) -> list[Comment]:
        return comments

    result = await stages.verify_stage("key", Workflow(), str(repo), VERIFY, load)

    assert statuses == []
    [(cwd, prompt)] = runs
    assert cwd == str(worktree)
    assert "# Approved design\n\n**[designer]**" in prompt
    assert "# Approved build: the builder's summary\n\n**[builder]**" in prompt
    assert "arvind: Mind the empty state." in prompt
    assert "The builder stopped" not in prompt
    assert verdict_of(result.text) is True
    assert tree_line(approved or "") in result.text
    assert result.cost_usd == 0.5


async def test_a_verifier_that_edits_the_worktree_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, comments = await built(tmp_path)
    fake_verifier(monkeypatch, "Fixed the format.\nVERDICT: pass", worktree / "app.py")

    async def load(_: Issue) -> list[Comment]:
        return comments

    result = await stages.verify_stage("key", Workflow(), str(repo), VERIFY, load)

    assert verdict_of(result.text) is False
    assert "The worktree changed while the verifier ran" in result.text


async def test_the_verifier_does_not_start_on_a_changed_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, comments = await built(tmp_path)
    runs, statuses = fake_verifier(monkeypatch, "VERDICT: pass")
    (worktree / "app.py").write_text("v3\n")

    async def load(_: Issue) -> list[Comment]:
        return comments

    with pytest.raises(WorktreeError, match="changed since its build was handed off"):
        await stages.verify_stage("key", Workflow(), str(repo), VERIFY, load)
    assert (runs, statuses) == ([], [])


async def test_the_verifier_needs_a_design_and_a_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, comments = await built(tmp_path)
    runs, _ = fake_verifier(monkeypatch, "VERDICT: pass")

    async def load(_: Issue) -> list[Comment]:
        return comments[:1]

    with pytest.raises(LinearError, match="no design and build to verify"):
        await stages.verify_stage("key", Workflow(), str(repo), VERIFY, load)
    assert runs == []


SKIP_DESIGN = Workflow(team="Pre", stages=("build", "verify"), gates=("verify",))


async def test_a_pipeline_without_design_verifies_a_build_from_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, comments = await built(tmp_path)
    runs, _ = fake_verifier(monkeypatch, "Checked it.\nVERDICT: pass")

    async def load(_: Issue) -> list[Comment]:
        return comments[1:2]

    await stages.verify_stage("key", SKIP_DESIGN, str(repo), VERIFY, load)

    prompt = runs[0][1]
    assert "This project has no design stage: the task above is the spec." in prompt
    assert "A screen." not in prompt


async def test_a_pipeline_without_design_still_needs_a_build_to_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = await built(tmp_path)
    runs, _ = fake_verifier(monkeypatch, "VERDICT: pass")

    async def load(_: Issue) -> list[Comment]:
        return []

    with pytest.raises(LinearError, match="has no build to verify"):
        await stages.verify_stage("key", SKIP_DESIGN, str(repo), VERIFY, load)
    assert runs == []


async def test_a_builder_without_a_design_stage_builds_from_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, _ = await built(tmp_path)
    prompts: list[str] = []

    async def run_build(worktree, prompt, on_event, inbox, identifier) -> AgentResult:
        prompts.append(prompt)
        return AgentResult("Built it.\nCOMMIT: feat: setup", 1.0)

    async def set_status(api_key: str, task: Issue, status: str) -> None:
        pass

    async def load(_: Issue) -> list[Comment]:
        return []

    monkeypatch.setattr(stages, "run_build", run_build)
    monkeypatch.setattr(stages, "set_status", set_status)
    build = issue(1, "Add a setup screen", "build", "Todo", "unstarted")

    await stages.build_stage("key", SKIP_DESIGN, str(repo), build, load)
    assert "has no design stage" in prompts[0]

    with pytest.raises(LinearError, match="has no design comment to build from"):
        await stages.build_stage("key", Workflow(), str(repo), build, load)


async def test_run_stage_posts_the_verifier_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, comments = await built(tmp_path)
    fake_verifier(monkeypatch, "VERDICT: pass")
    posted: list[tuple[str, str]] = []

    async def finish_stage(
        api_key: str, workflow: Workflow, task: Issue, role: str, text: str
    ) -> None:
        posted.append((role, text))

    async def load(_: Issue) -> list[Comment]:
        return comments

    monkeypatch.setattr(stages, "finish_stage", finish_stage)
    await stages.run_stage("key", Workflow(), str(repo), VERIFY, load)
    [(role, text)] = posted
    assert role == "verifier"
    assert verdict_of(text) is True


def test_the_builder_reads_the_verifier_findings_as_feedback() -> None:
    comments = [
        Comment("bot", "**[builder]**\n\nBuilt it.", "1"),
        Comment("bot", "**[verifier]**\n\nThe test is missing.", "2"),
        Comment("arvind", "Add the test.", "3"),
        Comment("bot", "**[operator]** The builder stopped.", "4"),
    ]
    assert [c.created_at for c in comments if c.is_feedback] == ["2", "3"]
    assert [c.is_handoff for c in comments] == [True, True, False, False]


async def test_a_build_runs_on_into_its_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, comments = await built(tmp_path)
    comments = comments[:1]
    runs, _ = fake_verifier(monkeypatch, "Checked it.\nVERDICT: pass")
    handed: list[tuple[str, str, str]] = []
    posted: list[tuple[str, str, str]] = []
    nexts: list[str] = []
    inboxes: list[int] = []

    async def run_build(worktree, prompt, on_event, inbox, identifier) -> AgentResult:
        await asyncio.to_thread((Path(worktree) / "app.py").write_text, "v2\n")
        return AgentResult("Built it.\nCOMMIT: feat: setup", 1.0)

    async def hand_on(
        api_key: str, workflow: Workflow, task: Issue, role: str, text: str, stage: str
    ):
        handed.append((task.stage, role, stage))
        comments.append(Comment("bot", f"**[{role}]**\n\n{text}", "2"))

    async def finish_stage(
        api_key: str, workflow: Workflow, task: Issue, role: str, text: str
    ) -> None:
        posted.append((task.stage, task.status, role))

    async def load(_: Issue) -> list[Comment]:
        return list(comments)

    def inbox():
        inboxes.append(len(inboxes))
        return None

    monkeypatch.setattr(stages, "run_build", run_build)
    monkeypatch.setattr(stages, "hand_on", hand_on)
    monkeypatch.setattr(stages, "finish_stage", finish_stage)
    build = issue(1, "Add a setup screen", "build", "In Progress", "started")

    result = await stages.run_stage(
        "key", Workflow(), str(repo), build, load, inboxes=inbox, on_next=nexts.append
    )

    assert handed == [("build", "builder", "verify")]
    assert nexts == ["verify"]
    assert [cwd for cwd, _ in runs] == [str(worktree)]
    assert posted == [("verify", "In Progress", "verifier")]
    assert inboxes == [0, 1]
    assert verdict_of(result.text) is True
    assert result.cost_usd == 1.5


async def test_a_gated_build_stops_for_review_instead_of_running_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _worktree, comments = await built(tmp_path)
    posted: list[tuple[str, str]] = []
    handed: list[str] = []
    nexts: list[str] = []

    async def run_build(worktree, prompt, on_event, inbox, identifier) -> AgentResult:
        await asyncio.to_thread((Path(worktree) / "app.py").write_text, "v2\n")
        return AgentResult("Built it.\nCOMMIT: feat: setup", 1.0)

    async def hand_on(*args) -> None:
        handed.append("handed on")

    async def finish_stage(
        api_key: str, workflow: Workflow, task: Issue, role: str, text: str
    ) -> None:
        posted.append((task.stage, role))

    async def load(_: Issue) -> list[Comment]:
        return list(comments[:1])

    monkeypatch.setattr(stages, "run_build", run_build)
    monkeypatch.setattr(stages, "hand_on", hand_on)
    monkeypatch.setattr(stages, "finish_stage", finish_stage)
    gated = Workflow(team="Pre", stages=("build", "verify"), gates=("build", "verify"))
    build = issue(1, "Add a setup screen", "build", "In Progress", "started")

    await stages.run_stage("key", gated, str(repo), build, load, on_next=nexts.append)

    assert (posted, handed, nexts) == ([("build", "builder")], [], [])


async def test_a_design_stops_for_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[str] = []
    nexts: list[str] = []

    async def run_design(repo, prompt, on_event, inbox, identifier) -> AgentResult:
        return AgentResult("## Approach\nA screen.", 0.2)

    async def finish_stage(
        api_key: str, workflow: Workflow, task: Issue, role: str, text: str
    ) -> None:
        posted.append(role)

    async def set_status(api_key: str, task: Issue, status: str) -> None:
        pass

    async def load(_: Issue) -> list[Comment]:
        return []

    monkeypatch.setattr(stages, "run_design", run_design)
    monkeypatch.setattr(stages, "finish_stage", finish_stage)
    monkeypatch.setattr(stages, "set_status", set_status)
    design = issue(1, "Add a setup screen", "design")

    await stages.run_stage(
        "key", Workflow(), str(tmp_path), design, load, on_next=nexts.append
    )

    assert (posted, nexts) == (["designer"], [])


@pytest.mark.parametrize(
    ("job_stage", "issue_stage", "stops"),
    [
        ("build", "build", False),
        ("verify", "build", False),
        ("build", "verify", False),
        ("design", "build", True),
        ("verify", "design", True),
    ],
)
def test_a_job_handing_on_is_not_superseded(
    job_stage: str, issue_stage: str, stops: bool
) -> None:
    running = job("PRE-1", "running", job_stage)
    task = issue(1, "Task", issue_stage, "In Progress", "started")
    assert (superseded(running, task, Workflow()) is not None) is stops


async def test_each_stage_gets_its_own_guide_from_the_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _, comments = await built(tmp_path)
    for role in ("designer", "builder", "verifier"):
        write_guide(str(repo), role, f"The {role} rule.")
    prompts: dict[str, str] = {}

    def recorder(role: str):
        async def run(cwd, prompt, on_event, inbox, identifier) -> AgentResult:
            prompts[role] = prompt
            return AgentResult("Done.\nVERDICT: pass", 0.1)

        return run

    async def set_status(api_key: str, task: Issue, status: str) -> None:
        pass

    async def load(_: Issue) -> list[Comment]:
        return comments

    monkeypatch.setattr(stages, "run_design", recorder("designer"))
    monkeypatch.setattr(stages, "run_build", recorder("builder"))
    monkeypatch.setattr(stages, "run_verify", recorder("verifier"))
    monkeypatch.setattr(stages, "set_status", set_status)
    await stages.design_stage(
        "key", Workflow(), str(repo), issue(1, "T", "design"), load
    )
    await stages.build_stage("key", Workflow(), str(repo), issue(1, "T", "build"), load)
    await stages.verify_stage("key", Workflow(), str(repo), VERIFY, load)
    for role, prompt in prompts.items():
        assert f"# This project's guide for the {role}" in prompt
        assert f"The {role} rule." in prompt
        others = {"designer", "builder", "verifier"} - {role}
        assert not any(f"The {other} rule." in prompt for other in others)
    assert len(prompts) == 3


def test_a_project_without_a_guide_adds_nothing_to_the_prompt() -> None:
    task = issue(1, "T", "design")
    assert build_design_prompt(task, []) == build_design_prompt(task, [], None)
    assert "guide" not in build_design_prompt(task, []).lower()
