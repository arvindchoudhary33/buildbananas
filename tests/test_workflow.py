"""The workflow's Linear team, project and statuses, from `.buildbananas/config.toml`."""

import stat
from pathlib import Path

import pytest
from conftest import issue

from buildbananas.core.models import gate_problem
from buildbananas.core.workflow import (
    ConfigError,
    Workflow,
    parse_config,
    render_config,
    status_problems,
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


def test_the_projects_workflow_decides_the_gate() -> None:
    task = issue(1, "Fix it", "design", status="Needs review")
    assert gate_problem(task, Workflow()) == (
        "PRE-1 is not waiting at a gate (Needs review)"
    )
    assert CUSTOM.gate == "Needs review"
    assert gate_problem(task, CUSTOM) is None


SMALL = Workflow(team="Pre", stages=("build", "verify"), gates=("verify",))
SMALL_CONFIG = (
    '[linear]\nteam = "Pre"\nproject = "P"\n'
    '[statuses]\nnew = "Todo"\nworking = "In Progress"\ngate = "In Review"\n'
    'done = "Done"\ncanceled = "Canceled"\n'
)


def test_the_default_pipeline_is_todays() -> None:
    flow = Workflow()
    assert flow.first_stage() == "design"
    assert [flow.next_stage(s) for s in ("design", "build", "verify", "x")] == [
        "build",
        "verify",
        None,
        None,
    ]
    assert [flow.runs_on(s) for s in flow.stages] == [None, "verify", None]
    assert [flow.sent_back_to(s) for s in flow.stages] == ["design", "build", "build"]
    assert flow.sent_back_to("no-stage") == "no-stage"


def test_a_stage_without_a_gate_runs_the_next_straight_away() -> None:
    assert SMALL.first_stage() == "build"
    assert SMALL.runs_on("build") == "verify"
    assert SMALL.sent_back_to("verify") == "build"
    both = Workflow(team="Pre", stages=("build", "verify"), gates=("build", "verify"))
    assert both.runs_on("build") is None
    assert both.sent_back_to("verify") == "verify"


def test_a_pipeline_round_trips_through_the_config() -> None:
    text = render_config(SMALL)
    assert text.endswith(
        '[pipeline]\nstages = ["build", "verify"]\ngates = ["verify"]\n'
    )
    assert parse_config(text) == SMALL
    assert "[pipeline]" not in render_config(Workflow(team="Pre"))


def test_without_a_pipeline_section_the_default_pipeline_applies() -> None:
    assert parse_config(SMALL_CONFIG).stages == ("design", "build", "verify")
    assert parse_config(SMALL_CONFIG).gates == ("design", "verify")
    only_stages = SMALL_CONFIG + '[pipeline]\ngates = ["design", "verify"]\n'
    assert parse_config(only_stages).stages == ("design", "build", "verify")


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ('stages = ["build", "verify"]\n', "needs gates when it changes the stages"),
        ('stages = []\ngates = []\n', "needs at least one stage"),
        ('stages = ["build", "ship"]\ngates = ["ship"]\n', "unknown stage ship"),
        ('stages = ["verify", "build"]\ngates = ["build"]\n', "must be in the order"),
        ('stages = ["build", "build"]\ngates = ["build"]\n', "lists a stage twice"),
        ('stages = ["build"]\ngates = ["build", "verify"]\n', "verify, which does not run"),
        ('stages = ["build", "verify"]\ngates = ["build"]\n', "last stage, verify, must be a gate"),
        ('stages = "build"\ngates = ["build"]\n', "stages must be a list of stage names"),
        ('stage = ["build"]\n', "Unknown key in \\[pipeline\\]: stage"),
    ],
)  # fmt: skip
def test_a_broken_pipeline_says_what_is_wrong(section: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(SMALL_CONFIG + "[pipeline]\n" + section)
