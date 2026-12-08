"""The workflow's Linear team, project and statuses, from `.buildbananas/config.toml`."""

import stat
from pathlib import Path

import pytest
from conftest import issue

from buildbananas.core import workflow as workflow_module
from buildbananas.core.models import gate_problem
from buildbananas.core.workflow import (
    ConfigError,
    Workflow,
    parse_config,
    render_config,
    status_problems,
    workflow,
)
from buildbananas.services.config import read_workflow, write_config

CUSTOM = Workflow(
    team="Platform",
    project="Payments",
    new="Ready",
    working="Doing",
    gate="Needs review",
    done="Shipped",
    canceled="Dropped",
)
STATES = {
    "Ready": "unstarted",
    "Doing": "started",
    "Needs review": "started",
    "Shipped": "completed",
    "Dropped": "canceled",
}


def test_without_a_config_file_todays_names_apply(tmp_path: Path) -> None:
    assert read_workflow(None) == Workflow()
    assert read_workflow(str(tmp_path)) == Workflow(
        project="Agent Workflow Harness",
        team=None,
        new="Todo",
        working="In Progress",
        gate="In Review",
        done="Done",
        canceled="Canceled",
    )


def test_a_written_config_reads_back(tmp_path: Path) -> None:
    path = write_config(str(tmp_path), CUSTOM)
    assert path == tmp_path / ".buildbananas" / "config.toml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert read_workflow(str(tmp_path)) == CUSTOM
    text = path.read_text()
    assert text.startswith('[linear]\nteam = "Platform"\nproject = "Payments"\n')
    assert 'gate = "Needs review"  # the task waits for your approval\n' in text


def test_names_with_quotes_and_unicode_survive_the_round_trip() -> None:
    chosen = Workflow(team='Team "A" \\ b', project="Café ✓", done="Done\tnow")
    assert parse_config(render_config(chosen)) == chosen


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[linear\n", "Not valid TOML"),
        ('linear = "Pre"\n', "linear must be a \\[linear\\] section"),
        ('[linear]\nteam = "Pre"\n', "needs both team and project"),
        ('[linear]\nteam = "Pre"\nproject = "P"\nkey = "x"\n', "Unknown key in \\[linear\\]: key"),
        ("[stages]\n", "Unknown section: stages"),
        ('[linear]\nteam = "Pre"\nproject = " "\n', "project must be a name"),
        ('[linear]\nteam = "Pre"\nproject = "P"\n[statuses]\nnew = 1\n', "new must be a name"),
        ('[linear]\nteam = "Pre"\nproject = "P"\n[statuses]\nnew = "Todo"\n', "missing working, gate, done, canceled"),
    ],
)  # fmt: skip
def test_a_broken_config_says_what_is_wrong(
    tmp_path: Path, text: str, message: str
) -> None:
    folder = tmp_path / ".buildbananas"
    folder.mkdir()
    (folder / "config.toml").write_text(text)
    with pytest.raises(ConfigError, match=message) as raised:
        read_workflow(str(tmp_path))
    assert str(folder / "config.toml") in str(raised.value)


def test_statuses_that_fit_the_team_have_no_problems() -> None:
    assert status_problems(CUSTOM, STATES) == []


def test_each_status_is_checked_against_the_team() -> None:
    chosen = Workflow(
        team="Platform",
        new="Ready",
        working="Doing",
        gate="Doing",
        done="Dropped",
        canceled="Gone",
    )
    assert status_problems(chosen, STATES) == [
        "done must be a completed status, but Dropped is canceled",
        "Platform has no status Gone (for canceled)",
        "new, working, gate must all be different statuses",
    ]
    assert status_problems(
        Workflow(team="Platform", new="Shipped", working="Doing", gate="Needs review",
                 done="Shipped", canceled="Dropped"),
        STATES,
    ) == ["new must be an open status, but Shipped is completed"]  # fmt: skip


def test_the_loaded_workflow_decides_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    task = issue(1, "Fix it", "design", status="Needs review")
    assert gate_problem(task) == "PRE-1 is not waiting at a gate (Needs review)"
    monkeypatch.setattr(workflow_module, "_current", CUSTOM)
    assert workflow().gate == "Needs review"
    assert gate_problem(task) is None
