"""Issues and comments on disk, so the board shows something before Linear answers.

A file that is missing, corrupt or from another version reads as nothing: the live fetch fills it in.
"""

import json
import os
import re
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import asdict
from pathlib import Path

from buildbananas.core.models import Comment, Issue

VERSION = 1
SAFE_NAME = re.compile(r"[A-Za-z0-9-]+")


class CacheError(Exception):
    pass


def default_root() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(cache) / "buildbananas"


def project_folder(root: Path, project: str) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-") or "project"
    return root / slug


class Cache:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def load_issues(self) -> tuple[list[Issue], float] | None:
        data = self._read(self.folder / "issues.json")
        try:
            issues = [
                Issue(**{**item, "labels": tuple(item["labels"])})
                for item in data["issues"]
            ]
            return issues, float(data["saved_at"])
        except (TypeError, KeyError, ValueError):
            return None

    def save_issues(self, issues: Iterable[Issue], saved_at: float) -> None:
        self._write(
            self.folder / "issues.json",
            {"saved_at": saved_at, "issues": [asdict(issue) for issue in issues]},
        )

    def load_comments(self, identifier: str) -> list[Comment] | None:
        path = self._comments_path(identifier)
        if path is None:
            return None
        data = self._read(path)
        try:
            return [Comment(**item) for item in data["comments"]]
        except (TypeError, KeyError):
            return None

    def save_comments(self, identifier: str, comments: Sequence[Comment]) -> None:
        path = self._comments_path(identifier)
        if path is not None:
            self._write(path, {"comments": [asdict(c) for c in comments]})

    def _comments_path(self, identifier: str) -> Path | None:
        if not SAFE_NAME.fullmatch(identifier):
            return None
        return self.folder / "comments" / f"{identifier}.json"

    def _read(self, path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != VERSION:
            return {}
        return data

    def _write(self, path: Path, data: dict) -> None:
        # Owner-only folders: the files hold issue text and comments from Linear.
        try:
            self.folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.folder.mkdir(mode=0o700, exist_ok=True)
            path.parent.mkdir(mode=0o700, exist_ok=True)
            descriptor, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                    json.dump({"version": VERSION, **data}, file)
                os.replace(temp, path)
            except BaseException:
                Path(temp).unlink(missing_ok=True)
                raise
        except OSError as error:
            raise CacheError(f"Could not write the cache at {path}: {error}") from error
