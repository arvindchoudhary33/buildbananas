from conftest import SAMPLE, issue

from buildbananas.ui.board_rows import (
    SPINNER,
    ClosedRow,
    StageRow,
    TaskRow,
    badge,
    build_rows,
)


def keys(rows) -> list[str]:
    return [row.key for row in rows]


def test_groups_follow_the_pipeline_and_sort_by_gate() -> None:
    rows = build_rows(SAMPLE, {})
    assert keys(rows) == [
        "stage:design",
        "PRE-336",
        "PRE-371",
        "PRE-391",
        "PRE-364",
        "stage:build",
        "PRE-304",
        "closed:build",
        "stage:verify",
        "PRE-390",
    ]
    assert rows[0] == StageRow("design", 4, 2, False)
    assert rows[7] == ClosedRow("build", 2, False)


def test_an_agent_lifts_a_task_above_in_progress() -> None:
    rows = build_rows(SAMPLE, {"PRE-364": "queued"})
    assert keys(rows)[1:5] == ["PRE-336", "PRE-371", "PRE-364", "PRE-391"]


def test_folding_hides_a_stage_and_closed_tasks_open_on_request() -> None:
    folded = build_rows(SAMPLE, {}, folded={"design"})
    assert keys(folded)[:2] == ["stage:design", "stage:build"]
    assert folded[0] == StageRow("design", 4, 2, True)

    opened = build_rows(SAMPLE, {}, open_closed={"build"})
    assert keys(opened)[5:10] == [
        "stage:build",
        "PRE-304",
        "closed:build",
        "PRE-337",
        "PRE-335",
    ]


def test_unknown_stages_follow_the_pipeline() -> None:
    loose = issue(1, "No label", "design")
    loose = loose.__class__(**{**loose.__dict__, "labels": ()})
    rows = build_rows([*SAMPLE, loose], {})
    assert keys(rows)[-2:] == ["stage:-", "PRE-1"]


def test_empty_project_has_no_rows() -> None:
    assert build_rows([], {}) == []


def test_badges() -> None:
    todo, review, working, done, canceled = (
        issue(1, "t", "design"),
        issue(2, "t", "design", "In Review", "started"),
        issue(3, "t", "design", "In Progress", "started"),
        issue(4, "t", "design", "Done", "completed"),
        issue(5, "t", "design", "Canceled", "canceled"),
    )
    assert badge(todo, None).glyph == "○"
    assert badge(review, None).label == "review"
    assert badge(working, None).glyph == "◐"
    assert badge(done, None).glyph == "✓"
    assert badge(canceled, None).glyph == "⊘"
    assert badge(todo, "queued").label == "queued"
    assert badge(todo, "running", frame=3).glyph == SPINNER[3]
    assert isinstance(build_rows([todo], {})[1], TaskRow)
