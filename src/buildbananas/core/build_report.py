"""The parts of a build or verify handoff the TUI reads back: the checks, the changed
files, the branch, the tree, the commit commands and the verdict.

One module writes and parses each, so the handoff and its readers agree.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

CHECKS_LINE = re.compile(r"^CHECKS:\s*(.+?)\s*$", re.MULTILINE)
CHECKS_LABEL = "**Checks:**"
CHECKS = re.compile(rf"^{re.escape(CHECKS_LABEL)}\s*(.+?)\s*$", re.MULTILINE)
PASSED = ("ok", "pass", "passed")
FAILED = ("fail", "failed")
TABLE_HEAD = "| File | + | - |\n|---|--:|--:|"
TABLE_ROW = re.compile(r"^\| `(.+)` \| (\d+|-) \| (\d+|-) \|$", re.MULTILINE)
BRANCH_LABEL = "**Branch:**"
BRANCH = re.compile(rf"^{re.escape(BRANCH_LABEL)} `(.+)`$", re.MULTILINE)
TREE_LABEL = "**Tree:**"
TREE = re.compile(rf"^{re.escape(TREE_LABEL)} `([0-9a-f]+)`$", re.MULTILINE)
VERDICT_LINE = re.compile(r"^VERDICT:\s*(.+?)\s*$", re.MULTILINE)
VERDICT_LABEL = "**Verdict:**"
VERDICT = re.compile(rf"^{re.escape(VERDICT_LABEL)} (pass|fail)$", re.MULTILINE)
COMMANDS = re.compile(r"^```fish\n(.*?)\n```$", re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class Check:
    name: str
    # None when the agent did not say ok or fail.
    passed: bool | None


@dataclass(frozen=True)
class FileChange:
    path: str
    # None for a binary file.
    added: int | None
    deleted: int | None


def parse_checks(text: str) -> tuple[Check, ...]:
    """`ruff check ok; pytest fail` as checks; the last word says how each went."""
    checks = []
    for item in text.split(";"):
        item = item.strip()
        if not item:
            continue
        name, _, verdict = item.rpartition(" ")
        word = verdict.lower().strip(".")
        if name and word in PASSED:
            checks.append(Check(name, True))
        elif name and word in FAILED:
            checks.append(Check(name, False))
        else:
            checks.append(Check(item, None))
    return tuple(checks)


def checks_of(handoff: str) -> tuple[Check, ...]:
    found = CHECKS.findall(handoff)
    return parse_checks(found[-1]) if found else ()


def changes_table(changes: Sequence[FileChange]) -> str:
    rows = [
        f"| `{change.path.replace('|', '¦')}` | {count(change.added)} | {count(change.deleted)} |"
        for change in changes
    ]
    return "\n".join([TABLE_HEAD, *rows])


def changes_of(handoff: str) -> tuple[FileChange, ...]:
    return tuple(
        FileChange(path, number(added), number(deleted))
        for path, added, deleted in TABLE_ROW.findall(handoff)
    )


def branch_line(branch: str) -> str:
    return f"{BRANCH_LABEL} `{branch}`"


def branch_of(handoff: str) -> str | None:
    found = BRANCH.findall(handoff)
    return found[-1] if found else None


def tree_line(tree: str) -> str:
    return f"{TREE_LABEL} `{tree}`"


def tree_of(handoff: str) -> str | None:
    """The git tree of the worktree the handoff describes."""
    found = TREE.findall(handoff)
    return found[-1] if found else None


def verdict_line(passed: bool) -> str:
    return f"{VERDICT_LABEL} {'pass' if passed else 'fail'}"


def verdict_of(handoff: str) -> bool | None:
    """Whether the verification passed; None when the handoff has no verdict."""
    found = VERDICT.findall(handoff)
    return found[-1] == "pass" if found else None


def commands_block(commands: str) -> str:
    return f"```fish\n{commands}\n```"


def commands_of(handoff: str) -> str | None:
    found = COMMANDS.findall(handoff)
    return found[-1] if found else None


def count(value: int | None) -> str:
    return "-" if value is None else str(value)


def number(text: str) -> int | None:
    return None if text == "-" else int(text)
