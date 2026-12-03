"""The parts of a build handoff the TUI reads back: the checks and the changed files.

One module writes and parses each, so the handoff and the Decide view agree.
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


def count(value: int | None) -> str:
    return "-" if value is None else str(value)


def number(text: str) -> int | None:
    return None if text == "-" else int(text)
