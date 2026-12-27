"""What a task needs from you, as a card: a verdict, a few signals, the handoff in one line per section.

No Textual here, so each state's card can be tested on its own.
"""

import re
import shlex
import time
from collections.abc import Sequence
from dataclasses import dataclass

from buildbananas.core.build_report import (
    VERDICT_LABEL,
    FileChange,
    changes_of,
    checks_of,
    verdict_of,
)
from buildbananas.core.commands import has_stage_chat
from buildbananas.core.jobs import DIED, Job, context_text, duration
from buildbananas.core.models import (
    Comment,
    Issue,
    handoff_tag,
    role_of,
)
from buildbananas.core.workflow import Workflow
from buildbananas.services.runner import DESIGN_SECTIONS
from buildbananas.ui.board_rows import short_age, stage_name

SECTION = re.compile(r"^##\s+(.+?)\s*$", re.M)
LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
FILE = re.compile(r"`([^`\s]+\.[A-Za-z0-9]+)`")
COMMIT = re.compile(r"^git commit -m (.+)$", re.M)
STAT_TOTAL = re.compile(r"^\s*(\d+ files? changed.*)$", re.M)
MINUS = "\N{MINUS SIGN}"
CHECK_MARKS = {True: ("✓", "work"), False: ("✗", "error"), None: ("?", "muted")}
NO_QUESTIONS = ("none", "no open questions", "n/a", "nothing")
OPEN_QUESTIONS = "Open questions"
FILES = "Files to change"
# Inline code, bold and italics: the card shows plain text.
INLINE_MARKS = re.compile(r"`|\*\*|__")


@dataclass(frozen=True)
class Signal:
    text: str
    tone: str


@dataclass(frozen=True)
class Section:
    """One line of the handoff; unfolded, the rest of it shows under the line.

    `items` are numbered, and start unfolded: open questions are decisions.
    """

    name: str
    line: str
    tone: str = "normal"
    items: tuple[str, ...] = ()
    chips: tuple[str, ...] = ()
    changes: tuple[FileChange, ...] = ()
    more: str = ""

    @property
    def foldable(self) -> bool:
        return bool(self.more or self.items or self.chips)

    @property
    def starts_open(self) -> bool:
        return bool(self.items)


@dataclass(frozen=True)
class Step:
    """One tool call, as the card lists it."""

    tool: str
    summary: str
    ago: str


@dataclass(frozen=True)
class Note:
    label: str
    body: str


@dataclass(frozen=True)
class Card:
    verdict: str
    tone: str = "bright"
    detail: str = ""
    signals: tuple[Signal, ...] = ()
    note: Note | None = None
    sections: tuple[Section, ...] = ()
    text: str = ""
    steps_label: str = ""
    steps: tuple[Step, ...] = ()
    # (command id, label): the keys come from the keymap.
    actions: tuple[tuple[str, str], ...] = ()


def card(
    issue: Issue,
    workflow: Workflow,
    job: Job | None,
    comments: Sequence[Comment] | None,
    problem: str | None = None,
    now: float | None = None,
) -> Card:
    """`comments` is None while they load, or with `problem` when they could not."""
    now = time.time() if now is None else now
    if job is not None and job.active:
        return job_card(job, now)
    if job is not None and job.status == "failed":
        return failed_card(job, now)
    if issue.closed:
        return Card(issue.status, "muted", text=first_paragraph(issue.description))
    if issue.status == workflow.gate:
        return gate_card(issue, workflow, comments, problem)
    return ready_card(issue, workflow)


def job_card(job: Job, now: float) -> Card:
    state = job.state
    role = role_of(state.stage).capitalize()
    actions = (("chat", "steer"), ("cancel", "stop"))
    if job.status == "queued":
        return Card(
            f"{role} queued", detail="waiting for a free agent slot", actions=actions
        )
    elapsed = duration(now - (state.running_at or state.started_at))
    detail = [state.phase or "starting", elapsed, f"{state.tool_calls} tool calls"]
    if state.context_tokens:
        detail.append(context_text(state.context_tokens))
    if state.cost_usd is not None:
        detail.append(f"${state.cost_usd:.2f}")
    steps = steps_of(job, now)
    label = "Activity, latest first" if steps else ""
    if job.status == "stalled":
        quiet = duration(job.quiet_seconds or 0)
        return Card(
            f"{role} quiet for {quiet}",
            "review",
            " · ".join(detail),
            (
                Signal(
                    f"! No output for {quiet}. The last command may be hanging.",
                    "review",
                ),
            ),
            steps_label=label,
            steps=steps,
            actions=actions,
        )
    signals = [Signal("● working", "work")]
    if state.last_tool:
        signals.append(Signal(f"last tool {state.last_tool}", "muted"))
    if state.last_output_at is not None:
        signals.append(
            Signal(f"last output {ago(now - state.last_output_at)}", "muted")
        )
    return Card(
        f"{role} running",
        "bright",
        " · ".join(detail),
        tuple(signals),
        steps_label=label,
        steps=steps,
        actions=actions,
    )


def steps_of(job: Job, now: float) -> tuple[Step, ...]:
    return tuple(
        Step(call.tool, call.summary, short_age(now - call.at)) for call in job.activity
    )


def failed_card(job: Job, now: float) -> Card:
    state = job.state
    role = role_of(state.stage).capitalize()
    died = job.error == DIED
    ended = state.finished_at or state.heartbeat_at or state.started_at
    detail = [ago(now - ended)]
    if state.cost_usd is not None:
        detail.append(f"${state.cost_usd:.2f} spent")
    detail.append("no handoff")
    signals = () if died else (Signal(f"! {job.error}", "error"),)
    steps = steps_of(job, now)
    return Card(
        f"{role} {'died' if died else 'failed'}",
        "error",
        " · ".join(detail),
        signals,
        steps_label="What it did last" if steps else "",
        steps=steps,
        actions=(("run", "run again"), ("chat", "chat")),
    )


def gate_card(
    issue: Issue,
    workflow: Workflow,
    comments: Sequence[Comment] | None,
    problem: str | None,
) -> Card:
    stage = issue.stage
    title = f"{stage_name(stage).capitalize()} ready for your review"
    actions = gate_actions(issue, workflow)
    if comments is None:
        signal = (
            Signal(f"! Could not load the handoff: {problem}", "error")
            if problem
            else Signal("Loading the handoff…", "muted")
        )
        return Card(title, signals=(signal,), actions=actions)
    role = role_of(stage)
    handoffs = [
        i for i, c in enumerate(comments) if c.body.startswith(handoff_tag(role))
    ]
    if not handoffs:
        return Card(
            f"{stage_name(stage).capitalize()} waiting for your review",
            signals=(Signal(f"! No {role} handoff yet", "review"),),
            actions=actions,
        )
    latest = handoffs[-1]
    rounds = len(handoffs)
    handoff = comments[latest].body.removeprefix(handoff_tag(role)).strip()
    note = last_note(comments, handoffs, rounds)
    detail = f"round {rounds}" if rounds > 1 else ""
    if role == "builder":
        signals, sections = build_parts(handoff)
    elif role == "verifier":
        signals, sections = verify_parts(handoff)
    else:
        signals, sections = design_parts(handoff)
    if note and note.label.startswith("Your note on"):
        signals = (*signals, Signal("↺ answers your note", "bright"))
    return Card(title, "bright", detail, signals, note, sections, actions=actions)


def gate_actions(issue: Issue, workflow: Workflow) -> tuple[tuple[str, str], ...]:
    stage = issue.stage
    next_stage = workflow.next_stage(stage)
    if next_stage is not None:
        actions = [("approve", f"approve → {next_stage}")]
    elif stage in workflow.stages:
        actions = [("approve", f"approve → {workflow.done}")]
    else:
        actions = []
    back = workflow.sent_back_to(stage)
    to = "" if back == stage else f" to {back}"
    actions.append(("reject", f"send back{to} with a note"))
    if has_stage_chat(issue):
        actions.append(("chat", "discuss in chat"))
    return tuple(actions)


def last_note(
    comments: Sequence[Comment], handoffs: Sequence[int], rounds: int
) -> Note | None:
    """Feedback since this round, or else the note this round answers."""

    def notes(start: int, end: int) -> list[Comment]:
        return [c for c in comments[start:end] if not c.is_handoff and not c.is_record]

    latest = handoffs[-1]
    since = notes(latest + 1, len(comments))
    if since:
        return Note(f"Your note since round {rounds}", since[-1].body.strip())
    previous = handoffs[-2] + 1 if len(handoffs) > 1 else 0
    before = notes(previous, latest)
    if before and rounds > 1:
        return Note(f"Your note on round {rounds - 1}", before[-1].body.strip())
    return None


def design_parts(handoff: str) -> tuple[tuple[Signal, ...], tuple[Section, ...]]:
    found = split_sections(handoff)
    names = {name.lower() for name, _ in found}
    missing = [s for s in DESIGN_SECTIONS if s.lower() not in names]
    signals = [
        Signal(f"! missing {', '.join(missing)}", "review")
        if missing
        else Signal(f"✓ all {len(DESIGN_SECTIONS)} sections", "work")
    ]
    sections = []
    for name, body in found:
        if name.lower() == OPEN_QUESTIONS.lower():
            questions = open_questions(body)
            signals.append(
                Signal(f"! {plural(len(questions), 'open question')}", "review")
                if questions
                else Signal("✓ no open questions", "work")
            )
            line = f"{len(questions)} to answer" if questions else "none"
            sections.append(
                Section(name, line, "review" if questions else "muted", questions)
            )
        elif name.lower() == FILES.lower():
            sections.append(Section(name, one_line(body), chips=file_names(body)))
        else:
            sections.append(Section(name, one_line(body), more=rest(body)))
    return tuple(signals), tuple(sections)


def build_parts(handoff: str) -> tuple[tuple[Signal, ...], tuple[Section, ...]]:
    summary = handoff.split("**Worktree:**")[0].strip()
    signals = [
        Signal(f"{mark} {check.name}", tone)
        for check in checks_of(handoff)
        for mark, tone in [CHECK_MARKS[check.passed]]
    ]
    changes = changes_of(handoff)
    sections = [Section("Summary", one_line(summary), more=rest(summary))]
    if changes:
        added = sum(change.added or 0 for change in changes)
        deleted = sum(change.deleted or 0 for change in changes)
        signals.append(
            Signal(
                f"{plural(len(changes), 'file')} +{added} {MINUS}{deleted}", "bright"
            )
        )
        sections.append(Section("Changes", "", changes=changes))
    # Handoffs from before the table carry git's --stat total instead.
    elif total := STAT_TOTAL.search(handoff):
        signals.append(Signal(total.group(1).strip(), "bright"))
    if commit := COMMIT.search(handoff):
        try:
            message = shlex.split(commit.group(1))[0]
        except (ValueError, IndexError):
            message = commit.group(1)
        sections.append(Section("Commit", message, "bright"))
    return tuple(signals), tuple(sections)


def verify_parts(handoff: str) -> tuple[tuple[Signal, ...], tuple[Section, ...]]:
    findings = handoff.split(VERDICT_LABEL)[0].strip()
    passed = verdict_of(handoff)
    verdict = {
        True: Signal("✓ verified", "work"),
        False: Signal("✗ verification failed", "error"),
        None: Signal("? no verdict", "muted"),
    }[passed]
    checks = [
        Signal(f"{mark} {check.name}", tone)
        for check in checks_of(handoff)
        for mark, tone in [CHECK_MARKS[check.passed]]
    ]
    sections = [Section("Findings", one_line(findings), more=rest(findings))]
    # What `verification_text` adds below the verdict lines, when it failed the run.
    _, _, after = handoff.partition(VERDICT_LABEL)
    _, _, problems = after.partition("\n\n")
    if problems.strip():
        sections.append(
            Section("Why it failed", one_line(problems), "error", more=rest(problems))
        )
    return (verdict, *checks), tuple(sections)


def ready_card(issue: Issue, workflow: Workflow) -> Card:
    stage = issue.stage
    signals = [
        Signal(f"! blocked by {', '.join(issue.blockers)}", "review")
        if issue.blockers
        else Signal("✓ nothing blocking", "work")
    ]
    actions: tuple[tuple[str, str], ...] = ()
    if stage in workflow.stages:
        run = ("run", f"run the {role_of(stage)}")
        actions = (run, ("chat", "chat")) if has_stage_chat(issue) else (run,)
    else:
        signals.append(Signal(f"! {stage_name(stage)} has no agent yet", "muted"))
    return Card(
        "Ready to start",
        detail=stage_name(stage),
        signals=tuple(signals),
        text=first_paragraph(issue.description),
        actions=actions,
    )


def split_sections(markdown: str) -> list[tuple[str, str]]:
    heads = list(SECTION.finditer(markdown))
    if not heads:
        return []
    ends = [head.start() for head in heads[1:]] + [len(markdown)]
    return [
        (head.group(1), markdown[head.end() : end].strip())
        for head, end in zip(heads, ends, strict=True)
    ]


def plain(text: str) -> str:
    return " ".join(INLINE_MARKS.sub("", text).split())


def one_line(body: str) -> str:
    for raw in body.splitlines():
        line = raw.strip()
        if line and not line.startswith("```"):
            item = LIST_ITEM.match(line)
            return plain(item.group(1) if item else line)
    return "—"


def rest(body: str) -> str:
    """Everything after the line `one_line` shows.

    Paragraphs join into one line each; list items and code keep a line of their own.
    """
    lines: list[str] = []
    started = paragraph = fenced = False
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            fenced, paragraph = not fenced, False
        elif not started:
            started = bool(line)
            paragraph = started and not fenced and not LIST_ITEM.match(line)
        elif fenced:
            lines.append(raw.rstrip())
        elif not line:
            paragraph = False
        elif item := LIST_ITEM.match(line):
            lines.append(f"• {plain(item.group(1))}")
            paragraph = False
        elif paragraph and lines:
            lines[-1] += f" {plain(line)}"
        else:
            lines.append(plain(line))
            paragraph = True
    return "\n".join(lines)


def open_questions(body: str) -> tuple[str, ...]:
    items = tuple(
        plain(match.group(1))
        for line in body.splitlines()
        if (match := LIST_ITEM.match(line))
    )
    if items:
        return tuple(i for i in items if not is_none(i))
    text = plain(body)
    return () if not text or is_none(text) else (text,)


def is_none(text: str) -> bool:
    return text.lower().strip(" .*_").startswith(NO_QUESTIONS)


def file_names(body: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(FILE.findall(body)))


def first_paragraph(text: str) -> str:
    return text.strip().split("\n\n")[0].strip()


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def ago(seconds: float) -> str:
    short = short_age(seconds)
    return "just now" if short == "now" else f"{short} ago"
