from dataclasses import replace

from conftest import NOW, SAMPLE, issue

from buildbananas.core.jobs import DIED
from buildbananas.core.models import needs_you
from buildbananas.core.workflow import Workflow
from buildbananas.state.store import Filter
from buildbananas.ui.board_rows import (
    Badge,
    DoneRow,
    GapRow,
    GroupRow,
    TaskRow,
    age,
    badge,
    build_rows,
    group_of_key,
)

WORKFLOW = Workflow()


def keys(rows) -> list[str]:
    return [row.key for row in rows]


def test_groups_follow_what_you_do_next() -> None:
    rows = build_rows(SAMPLE, {}, WORKFLOW)
    assert keys(rows) == [
        "group:needs you",
        "PRE-336",
        "PRE-371",
        "gap:todo",
        "group:todo",
        "PRE-304",
        "PRE-391",
        "PRE-364",
        "PRE-390",
        "gap:done",
        "done",
    ]
    assert rows[0] == GroupRow("needs you", 2, False)
    assert rows[3] == GapRow("todo")
    assert rows[-1] == DoneRow(2, False)


def test_what_needs_you_waits_longest_first_and_the_rest_latest_first() -> None:
    older = replace(SAMPLE[1], updated_at="2025-12-01T00:00:00.000Z")
    rows = build_rows([SAMPLE[0], older, *SAMPLE[2:]], {}, WORKFLOW, done_open=True)
    assert keys(rows)[1:3] == ["PRE-371", "PRE-336"]
    assert keys(rows)[-2:] == ["PRE-337", "PRE-335"]


def test_agents_move_tasks_between_groups() -> None:
    rows = build_rows(
        SAMPLE,
        {
            "PRE-364": "running",
            "PRE-391": "queued",
            "PRE-390": "stalled",
            "PRE-304": "failed",
            "PRE-336": "running",
        },
        WORKFLOW,
    )
    assert keys(rows)[:9] == [
        "group:needs you",
        "PRE-390",
        "PRE-371",
        "PRE-304",
        "gap:running",
        "group:running",
        "PRE-391",
        "PRE-336",
        "PRE-364",
    ]
    assert "group:todo" not in keys(rows)


def test_needs_you_means_review_or_an_agent_that_stopped_wrong() -> None:
    review, todo, done = SAMPLE[0], SAMPLE[2], SAMPLE[5]
    assert needs_you(review, None, WORKFLOW)
    assert not needs_you(review, "running", WORKFLOW)
    assert needs_you(todo, "stalled", WORKFLOW) and needs_you(todo, "failed", WORKFLOW)
    assert not needs_you(todo, None, WORKFLOW) and not needs_you(
        todo, "queued", WORKFLOW
    )
    assert not needs_you(done, "failed", WORKFLOW)


def test_folding_hides_a_group_and_done_opens_on_request() -> None:
    folded = build_rows(SAMPLE, {}, WORKFLOW, folded={"needs you"})
    assert keys(folded)[:3] == ["group:needs you", "gap:todo", "group:todo"]
    assert folded[0] == GroupRow("needs you", 2, True)

    opened = build_rows(SAMPLE, {}, WORKFLOW, done_open=True)
    assert keys(opened)[-3:] == ["done", "PRE-337", "PRE-335"]
    assert opened[-3] == DoneRow(2, True)


def test_empty_project_has_no_rows() -> None:
    assert build_rows([], {}, WORKFLOW) == []


def test_only_done_tasks_have_no_gap() -> None:
    assert keys(build_rows(SAMPLE[5:7], {}, WORKFLOW)) == ["done"]


def test_every_word_must_match_the_id_title_or_status() -> None:
    def found(text: str) -> list[str]:
        return [i.identifier for i in SAMPLE if Filter(text).shows(i)]

    assert found("TUI") == ["PRE-336", "PRE-371", "PRE-304"]
    assert found("tui in review") == ["PRE-336", "PRE-371"]
    assert found("pre-39") == ["PRE-391", "PRE-390"]
    assert found("  ") == [i.identifier for i in SAMPLE]
    assert found("tui zzz") == []


def test_a_search_shows_matches_only_and_opens_what_holds_them() -> None:
    assert build_rows(SAMPLE, {}, WORKFLOW, board_filter=Filter("zzz")) == []
    rows = build_rows(
        SAMPLE, {}, WORKFLOW, folded={"todo"}, board_filter=Filter("worktree")
    )
    assert rows == [
        GroupRow("todo", 1, False),
        TaskRow(SAMPLE[7]),
        GapRow("done"),
        DoneRow(1, True),
        TaskRow(SAMPLE[6]),
    ]


def test_a_stage_filter_shows_one_stage_and_keeps_its_folds() -> None:
    rows = build_rows(SAMPLE, {}, WORKFLOW, board_filter=Filter(stage="build"))
    assert keys(rows) == ["group:todo", "PRE-304", "gap:done", "done"]
    folded = build_rows(
        SAMPLE, {}, WORKFLOW, {"todo"}, board_filter=Filter(stage="build")
    )
    assert keys(folded) == ["group:todo", "gap:done", "done"]
    assert build_rows(SAMPLE, {}, WORKFLOW, board_filter=Filter("tui", "verify")) == []


def test_badges() -> None:
    todo, review, working, done, canceled = (
        issue(1, "t", "design"),
        issue(2, "t", "design", "In Review", "started"),
        issue(3, "t", "build", "In Progress", "started"),
        issue(4, "t", "design", "Done", "completed"),
        issue(5, "t", "design", "Canceled", "canceled"),
    )
    assert badge(todo, None, WORKFLOW) == Badge("○", "muted", "design")
    assert badge(working, None, WORKFLOW) == Badge("○", "muted", "build")
    assert (badge(review, None, WORKFLOW).glyph, badge(review, None, WORKFLOW).tag) == (
        "●",
        "review",
    )
    assert badge(done, None, WORKFLOW).glyph == "✓"
    assert badge(canceled, None, WORKFLOW).glyph == "⊘"
    assert badge(todo, "queued", WORKFLOW).tag == "queued"
    assert (
        badge(working, "running", WORKFLOW).glyph,
        badge(working, "running", WORKFLOW).tag,
    ) == (
        "◐",
        "build",
    )
    assert badge(todo, "stalled", WORKFLOW).tag == "stalled"
    assert badge(todo, "failed", WORKFLOW, DIED).tag == "died"
    assert badge(todo, "failed", WORKFLOW, "boom").tag == "failed"


def test_age_fits_three_cells() -> None:
    def at(seconds: float) -> str:
        return age("2025-12-02T10:06:40Z", NOW + seconds)

    assert [at(s) for s in (0, 59, 60, 3599, 3600, 86_399)] == [
        "now",
        "now",
        "1m",
        "59m",
        "1h",
        "23h",
    ]
    assert [at(d * 86_400) for d in (1, 6, 7, 363, 364, 3650)] == [
        "1d",
        "6d",
        "1w",
        "51w",
        "1y",
        "10y",
    ]
    assert age("", NOW) == ""


def test_group_of_key() -> None:
    assert group_of_key("group:needs you") == "needs you"
    assert group_of_key("done") == "done"
    assert group_of_key("PRE-1") is None
    assert group_of_key("gap:todo") is None
