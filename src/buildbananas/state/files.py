"""Small versioned JSON files in owner-only folders, written atomically.

A file that is missing, corrupt or from another version reads as an empty dict.
"""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path


class WriteError(Exception):
    pass


def xdg_folder(variable: str, fallback: str) -> Path:
    base = os.environ.get(variable) or Path.home() / fallback
    return Path(base) / "buildbananas"


def slug(project: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-") or "project"


def project_folder(root: Path, project: str, repo: str | None) -> Path:
    """One folder per repo: two repos on one Linear project must not share a cache."""
    where = os.path.realpath(repo) if repo else ""
    digest = hashlib.sha1(where.encode()).hexdigest()[:8]
    return root / f"{slug(project)}-{digest}"


def read_json(path: Path, version: int) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != version:
        return {}
    return data


def write_json(folder: Path, path: Path, version: int, data: dict) -> None:
    """Write `path`, which sits in `folder` or one level below it."""
    # Owner-only folders: the files hold issue text and comments from Linear.
    try:
        folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.mkdir(mode=0o700, exist_ok=True)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        descriptor, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump({"version": version, **data}, file)
            os.replace(temp, path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
    except OSError as error:
        raise WriteError(f"Could not write {path}: {error}") from error
