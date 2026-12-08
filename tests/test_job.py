"""One job that runs several stages: the build, then its verification."""

import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from buildbananas.core import workflow as workflow_module
from buildbananas.core.jobs import Steer
from buildbananas.core.stream import Progress
from buildbananas.core.workflow import Workflow
from buildbananas.job import Job, JobError
from buildbananas.services.config import write_config
from buildbananas.state.job_files import append_steer, load_state, read_events


@pytest.fixture
def build_job(tmp_path: Path) -> Iterator[Job]:
    job = Job(tmp_path, "PRE-1", "build")
    yield job
    job.events.close()
    job.log.close()


def spent(job: Job, cost: float) -> None:
    progress = Progress()
    progress.cost_usd = cost
    job.on_event(progress, {"type": "assistant"})


def test_the_next_stage_is_saved_and_its_cost_adds_up(
    build_job: Job, tmp_path: Path
) -> None:
    spent(build_job, 1.0)
    build_job.next_stage("verify")
    state = load_state(tmp_path, "PRE-1")
    assert state is not None and state.stage == "verify"
    assert build_job.stage == "verify"
    spent(build_job, 0.25)
    assert build_job.state.cost_usd == 1.25
    build_job.next_stage("done")
    spent(build_job, 0.5)
    assert build_job.state.cost_usd == 1.75


async def test_a_new_stage_does_not_get_old_messages_again(
    build_job: Job, tmp_path: Path
) -> None:
    append_steer(tmp_path, "PRE-1", Steer(str(uuid.uuid4()), "use the helper"))
    first = build_job.inbox()
    assert (await asyncio.wait_for(anext(first), 5)).text == "use the helper"
    await first.aclose()
    append_steer(tmp_path, "PRE-1", Steer(str(uuid.uuid4()), "check the empty state"))
    second = build_job.inbox()
    assert (await asyncio.wait_for(anext(second), 5)).text == "check the empty state"
    await second.aclose()


def test_the_events_say_which_stage_runs(build_job: Job, tmp_path: Path) -> None:
    build_job.next_stage("verify")
    events, _ = read_events(tmp_path, "PRE-1", 0)
    assert [(e["type"], e["stage"]) for e in events] == [
        ("stage", "build"),
        ("stage", "verify"),
    ]
    assert all(isinstance(e["at"], float) for e in events)


def test_a_new_job_empties_the_events_before_naming_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = Job(tmp_path, "PRE-1", "build")
    spent(old, 1.0)
    old.events.close()
    old.log.close()
    seen: list[list[str]] = []

    def save_state(root: Path, state) -> None:
        events, _ = read_events(root, state.identifier, 0)
        seen.append([e["type"] for e in events])

    monkeypatch.setattr("buildbananas.job.save_state", save_state)
    new = Job(tmp_path, "PRE-1", "verify")
    new.events.close()
    new.log.close()
    assert seen == [[]]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A repo for the job, with the loaded workflow put back afterwards."""
    folder = tmp_path / "repo"
    (folder / ".buildbananas").mkdir(parents=True)
    monkeypatch.setenv("BUILDBANANAS_REPO", str(folder))
    monkeypatch.setattr(workflow_module, "_current", workflow_module.workflow())
    yield folder


async def test_the_job_runs_with_the_repos_config(
    build_job: Job, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = Workflow(team="Platform", project="Payments", working="Doing")
    write_config(str(repo), chosen)
    seen: list[Workflow] = []

    async def run_stage() -> None:
        seen.append(workflow_module.workflow())
        raise JobError("stop here")

    monkeypatch.setattr(build_job, "run_stage", run_stage)

    assert not await build_job.run()
    assert seen == [chosen]


async def test_a_broken_config_fails_the_job_before_it_runs(
    build_job: Job, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / ".buildbananas" / "config.toml").write_text("[linear\n")

    async def run_stage() -> None:
        raise AssertionError("ran with a broken config")

    monkeypatch.setattr(build_job, "run_stage", run_stage)

    assert not await build_job.run()
    state = load_state(build_job.root, "PRE-1")
    assert state is not None
    assert state.state == "failed"
    assert state.error is not None
    assert "config.toml: Not valid TOML" in state.error
