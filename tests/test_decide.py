from dataclasses import replace

from conftest import DISCUSSION, NOW, SAMPLE, issue, job

from buildbananas.core.build_report import FileChange, changes_table
from buildbananas.core.jobs import DIED, Activity
from buildbananas.core.models import Comment
from buildbananas.core.workflow import Workflow
from buildbananas.ui.decide import (
    Note,
    Section,
    Signal,
    Step,
    card,
    open_questions,
    rest,
)

WORKFLOW = Workflow()
REVIEW = SAMPLE[1]
DESIGN_ROUND_TWO = DISCUSSION["PRE-371"]


def comment(body: str) -> Comment:
    return Comment("arvind", body, "2026-12-01T13:00:00Z")


def test_a_design_round_shows_what_to_decide() -> None:
    shown = card(REVIEW, WORKFLOW, None, DESIGN_ROUND_TWO, now=NOW)
    assert (shown.verdict, shown.detail) == ("Design ready for your review", "round 2")
    assert shown.signals == (
        Signal("✓ all 4 sections", "work"),
        Signal("! 2 open questions", "review"),
        Signal("↺ answers your note", "bright"),
    )
    assert shown.note == Note(
        "Your note on round 1",
        "Keep the chat in the right pane, never stacked under the task.",
    )
    approach, files, risks, questions = shown.sections
    assert approach == Section(
        "Approach",
        "Swap the workspace between the task and its chat, so only one shows at a time.",
        more="• The chat keeps its session while hidden.",
    )
    assert approach.foldable and not approach.starts_open
    assert files.chips == (
        "ui/app.py",
        "ui/widgets/chat_dock.py",
        "ui/widgets/detail.py",
        "tests/test_chat_dock.py",
    )
    assert risks.line == "A hidden chat still streams, so its cost grows unseen."
    assert questions == Section(
        "Open questions",
        "2 to answer",
        "review",
        (
            "Should c on another task close the open chat, or keep both?",
            "Show the chat's cost in the status line?",
        ),
    )
    assert questions.starts_open
    assert [command for command, _ in shown.actions] == ["approve", "reject", "chat"]
    assert shown.actions[0] == ("approve", "approve → build")


def test_a_note_after_the_handoff_shows_instead() -> None:
    shown = card(
        REVIEW, WORKFLOW, None, [*DESIGN_ROUND_TWO, comment("Also check narrow")]
    )
    assert shown.note == Note("Your note since round 2", "Also check narrow")
    assert Signal("↺ answers your note", "bright") not in shown.signals


def test_a_first_round_with_missing_sections_and_no_questions() -> None:
    handoff = comment(
        "**[designer]**\n\n## Approach\nDo it.\n\n## Open questions\nNone."
    )
    shown = card(REVIEW, WORKFLOW, None, [handoff])
    assert shown.detail == "" and shown.note is None
    assert shown.signals == (
        Signal("! missing Files to change, Risks", "review"),
        Signal("✓ no open questions", "work"),
    )
    assert shown.sections[1] == Section("Open questions", "none", "muted")


def test_a_handoff_without_sections() -> None:
    shown = card(REVIEW, WORKFLOW, None, [comment("**[designer]**\n\nJust prose.")])
    assert shown.signals[0] == Signal(
        "! missing Approach, Files to change, Risks, Open questions", "review"
    )
    assert shown.sections == ()


def test_the_rest_of_a_section_shows_once_unfolded() -> None:
    body = "First line\nwraps on.\n\nA paragraph\nin two lines.\n- one\n- `two`\n\n```\n  code\n```"
    assert rest(body) == "wraps on.\nA paragraph in two lines.\n• one\n• two\n  code"
    assert rest("Only a line.") == ""
    assert not Section("Commit", "feat: x").foldable


def test_open_questions_as_a_list_or_prose() -> None:
    assert open_questions("- A?\n- none") == ("A?",)
    assert open_questions("Is **this** right?") == ("Is this right?",)
    assert open_questions("No open questions.") == ()
    assert open_questions("") == ()


def test_the_review_waits_for_the_handoff() -> None:
    assert card(REVIEW, WORKFLOW, None, None).signals == (
        Signal("Loading the handoff…", "muted"),
    )
    failed = card(REVIEW, WORKFLOW, None, None, "offline")
    assert failed.signals == (Signal("! Could not load the handoff: offline", "error"),)
    missing = card(REVIEW, WORKFLOW, None, [comment("hello")])
    assert missing.verdict == "Design waiting for your review"
    assert missing.signals == (Signal("! No designer handoff yet", "review"),)


def test_a_build_round_shows_its_summary_stat_and_commit() -> None:
    build = issue(5, "Setup", "build", "In Review", "started")
    handoff = comment(
        "**[builder]**\n\nAdded the setup screen.\n\nChecked with ruff.\n\n"
        "**Worktree:** `/w/PRE-5`\n**Branch:** `pre-5`\n\n"
        "```\n M ui/app.py\n```\n\n"
        "```\n ui/app.py | 4 +++-\n 1 file changed, 3 insertions(+), 1 deletion(-)\n```\n\n"
        "```fish\ncd /w/PRE-5\ngit status\ngit add ui/app.py\n"
        "git commit -m 'feat(setup): add a setup screen'\n```"
    )
    shown = card(build, WORKFLOW, None, [handoff])
    assert shown.verdict == "Build ready for your review"
    assert shown.signals == (
        Signal("1 file changed, 3 insertions(+), 1 deletion(-)", "bright"),
    )
    assert shown.sections == (
        Section("Summary", "Added the setup screen.", more="Checked with ruff."),
        Section("Commit", "feat(setup): add a setup screen", "bright"),
    )
    assert shown.actions[0] == ("approve", "approve → verify")


def test_verify_at_the_gate_approves_to_done_or_goes_back_to_build() -> None:
    verify = issue(6, "Check", "verify", "In Review", "started")
    actions = card(verify, WORKFLOW, None, []).actions
    assert actions == (
        ("approve", "approve → Done"),
        ("reject", "send back to build with a note"),
    )


def test_a_running_agent() -> None:
    running = job("PRE-364", "running")
    running.state.phase = "editing"
    running.state.tool_calls = 23
    running.state.cost_usd = 0.84
    running.state.last_tool = "Edit"
    running.state.last_output_at = NOW - 12
    shown = card(SAMPLE[2], WORKFLOW, running, None, now=252.0)
    assert shown.verdict == "Designer running"
    assert shown.detail == "editing · 4m12s · 23 tool calls · $0.84"
    assert shown.actions == (("chat", "steer"), ("cancel", "stop"))
    running.state.context_tokens = 212_480
    shown = card(SAMPLE[2], WORKFLOW, running, None, now=252.0)
    assert shown.detail == "editing · 4m12s · 23 tool calls · 212k context · $0.84"
    shown = card(SAMPLE[2], WORKFLOW, running, None, now=NOW)
    assert shown.signals[1:] == (
        Signal("last tool Edit", "muted"),
        Signal("last output just now", "muted"),
    )


def test_a_queued_and_a_stalled_agent() -> None:
    queued = card(SAMPLE[2], WORKFLOW, job("PRE-364", "queued"), None)
    assert (queued.verdict, queued.detail) == (
        "Designer queued",
        "waiting for a free agent slot",
    )
    stalled = replace(job("PRE-364", "stalled"), quiet_seconds=660)
    shown = card(SAMPLE[2], WORKFLOW, stalled, None, now=900.0)
    assert (shown.verdict, shown.tone) == ("Designer quiet for 11m00s", "review")
    assert shown.signals[0].text.startswith("! No output for 11m00s")


def test_an_agent_that_died_or_failed() -> None:
    died = replace(job("PRE-304", "failed", "build"), error=DIED)
    died.state.cost_usd = 0.3
    shown = card(SAMPLE[4], WORKFLOW, died, None, now=7200.0)
    assert (shown.verdict, shown.tone) == ("Builder died", "error")
    assert shown.detail == "2h ago · $0.30 spent · no handoff"
    assert shown.signals == ()
    assert shown.actions == (("run", "run again"), ("chat", "chat"))
    failed = card(SAMPLE[4], WORKFLOW, job("PRE-304", "failed", "build"), None)
    assert failed.verdict == "Builder failed"
    assert failed.signals == (Signal("! boom", "error"),)


def test_a_task_ready_to_start() -> None:
    todo = replace(SAMPLE[2], description="First part.\n\nSecond part.")
    shown = card(todo, WORKFLOW, None, None)
    assert (shown.verdict, shown.detail) == ("Ready to start", "design")
    assert shown.signals == (Signal("✓ nothing blocking", "work"),)
    assert shown.text == "First part."
    assert shown.actions == (("run", "run the designer"), ("chat", "chat"))
    blocked = card(replace(todo, blockers=("PRE-410",)), WORKFLOW, None, None)
    assert blocked.signals == (Signal("! blocked by PRE-410", "review"),)
    verify = card(SAMPLE[7], WORKFLOW, None, None)
    assert verify.actions == (("run", "run the verifier"),)
    assert verify.signals == (Signal("✓ nothing blocking", "work"),)
    unknown = card(replace(todo, labels=()), WORKFLOW, None, None)
    assert unknown.actions == ()
    assert Signal("! no stage has no agent yet", "muted") in unknown.signals


def test_a_closed_task() -> None:
    shown = card(SAMPLE[5], WORKFLOW, None, None)
    assert (shown.verdict, shown.tone, shown.actions) == ("Done", "muted", ())


def test_a_build_shows_its_checks_and_each_file() -> None:
    build = issue(5, "Setup", "build", "In Review", "started")
    changes = (FileChange("ui/setup.py", 148, 0), FileChange("ui/app.py", 22, 3))
    handoff = comment(
        "**[builder]**\n\nAdded the setup screen.\n\n"
        "**Worktree:** `/w/PRE-5`\n**Branch:** `pre-5`\n\n"
        "**Checks:** ruff check ok; pytest fail\n\n"
        f"{changes_table(changes)}\n\n"
        "```fish\ngit commit -m 'feat(setup): add a setup screen'\n```"
    )
    shown = card(build, WORKFLOW, None, [handoff])
    assert shown.signals == (
        Signal("✓ ruff check", "work"),
        Signal("✗ pytest", "error"),
        Signal("2 files +170 \N{MINUS SIGN}3", "bright"),
    )
    assert [s.name for s in shown.sections] == ["Summary", "Changes", "Commit"]
    assert shown.sections[1].changes == changes


def test_an_agent_lists_what_it_did_last() -> None:
    calls = (Activity("Edit", "src/job.py", 988.0), Activity("Read", "a.py", 940.0))
    running = replace(job("PRE-364", "running"), activity=calls)
    shown = card(SAMPLE[2], WORKFLOW, running, None, now=1000.0)
    assert shown.steps_label == "Activity, latest first"
    assert shown.steps == (
        Step("Edit", "src/job.py", "now"),
        Step("Read", "a.py", "1m"),
    )
    died = replace(job("PRE-364", "failed"), error=DIED, activity=calls)
    assert (
        card(SAMPLE[2], WORKFLOW, died, None, now=1000.0).steps_label
        == "What it did last"
    )
    assert card(SAMPLE[2], WORKFLOW, job("PRE-364", "running"), None).steps == ()


def test_a_verification_shows_its_verdict_checks_and_findings() -> None:
    verify = issue(6, "Check", "verify", "In Review", "started")
    handoff = comment(
        "**[verifier]**\n\nAll good.\n\nRan every check.\n\n"
        "**Verdict:** pass\n**Tree:** `abc123`\n**Checks:** ruff check ok; pytest ok"
    )
    shown = card(verify, WORKFLOW, None, [handoff])
    assert shown.verdict == "Verify ready for your review"
    assert shown.signals == (
        Signal("✓ verified", "work"),
        Signal("✓ ruff check", "work"),
        Signal("✓ pytest", "work"),
    )
    assert shown.sections == (
        Section("Findings", "All good.", more="Ran every check."),
    )


def test_a_failed_verification_says_why() -> None:
    verify = issue(6, "Check", "verify", "In Review", "started")
    handoff = comment(
        "**[verifier]**\n\nFixed the format.\n\n**Verdict:** fail\n**Tree:** `def`"
        "\n\nThe worktree changed while the verifier ran (tree `def`, approved `abc`)"
        ", so it did not check the approved build:\n\n```\nM app.py\n```"
    )
    shown = card(verify, WORKFLOW, None, [handoff])
    assert shown.signals == (Signal("✗ verification failed", "error"),)
    assert shown.sections[1] == Section(
        "Why it failed",
        "The worktree changed while the verifier ran (tree def, approved abc), "
        "so it did not check the approved build:",
        "error",
        more="M app.py",
    )


def test_the_actions_at_a_gate_follow_the_pipeline() -> None:
    small = Workflow(team="Pre", stages=("build", "verify"), gates=("verify",))
    gated = Workflow(team="Pre", stages=("build", "verify"), gates=("build", "verify"))
    build = issue(6, "Make", "build", "In Review", "started")
    verify = issue(6, "Check", "verify", "In Review", "started")
    assert card(verify, small, None, []).actions[1] == (
        "reject",
        "send back to build with a note",
    )
    assert card(verify, gated, None, []).actions[1] == (
        "reject",
        "send back with a note",
    )
    assert card(build, gated, None, []).actions[0] == ("approve", "approve → verify")
    design = issue(6, "Plan", "design", "In Review", "started")
    assert [a[0] for a in card(design, small, None, []).actions] == [
        "reject",
        "chat",
    ]
