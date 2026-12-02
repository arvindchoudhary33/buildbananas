"""Issues and comments on disk, so the board shows something before Linear answers.

A file that is missing, corrupt or from another version reads as nothing: the live fetch fills it in.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict
from pathlib import Path

from buildbananas.core.models import Comment, Issue
from buildbananas.state.files import read_json, write_json, xdg_folder

VERSION = 2
SAFE_NAME = re.compile(r"[A-Za-z0-9-]+")


def default_root() -> Path:
    return xdg_folder("XDG_CACHE_HOME", ".cache")


class Cache:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def load_issues(self) -> tuple[list[Issue], float] | None:
        data = read_json(self.folder / "issues.json", VERSION)
        try:
            issues = [
                Issue(
                    **{
                        **item,
                        "labels": tuple(item["labels"]),
                        "blockers": tuple(item["blockers"]),
                    }
                )
                for item in data["issues"]
            ]
            return issues, float(data["saved_at"])
        except (TypeError, KeyError, ValueError):
            return None

    def save_issues(self, issues: Iterable[Issue], saved_at: float) -> None:
        write_json(
            self.folder,
            self.folder / "issues.json",
            VERSION,
            {"saved_at": saved_at, "issues": [asdict(issue) for issue in issues]},
        )

    def load_comments(self, identifier: str) -> list[Comment] | None:
        path = self._comments_path(identifier)
        if path is None:
            return None
        data = read_json(path, VERSION)
        try:
            return [Comment(**item) for item in data["comments"]]
        except (TypeError, KeyError):
            return None

    def save_comments(self, identifier: str, comments: Sequence[Comment]) -> None:
        path = self._comments_path(identifier)
        if path is not None:
            write_json(
                self.folder, path, VERSION, {"comments": [asdict(c) for c in comments]}
            )

    def _comments_path(self, identifier: str) -> Path | None:
        if not SAFE_NAME.fullmatch(identifier):
            return None
        return self.folder / "comments" / f"{identifier}.json"
