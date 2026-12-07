"""Each role's guide to the project: how this project is designed, built and checked.

They live in the project repo, under `.buildbananas/`, so they are reviewed and
committed like code. A stage agent and a task chat get their role's guide in
their brief; without one, they work the project out from the repo.
"""

import os
import tempfile
from pathlib import Path

from buildbananas.core.models import ROLES

GUIDES_FOLDER = ".buildbananas"
GUIDE_ROLES = tuple(ROLES.values())


class GuideError(Exception):
    pass


def guide_path(repo: str, role: str) -> Path:
    return Path(repo) / GUIDES_FOLDER / f"{role}.md"


def read_guide(repo: str, role: str) -> str | None:
    """The role's guide, or None when there is none or it cannot be read."""
    try:
        text = guide_path(repo, role).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return text.strip() or None


def write_guide(repo: str, role: str, text: str) -> Path:
    """Replace the role's guide in one step, so an agent never reads half of it."""
    if role not in GUIDE_ROLES:
        raise GuideError(f"No such role: {role} (one of {', '.join(GUIDE_ROLES)})")
    path = guide_path(repo, role)
    draft: str | None = None
    try:
        path.parent.mkdir(exist_ok=True)
        descriptor, draft = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text.strip() + "\n")
        # A project file, committed like any other: not mkstemp's owner-only mode.
        os.chmod(draft, 0o644)
        os.replace(draft, path)
    except OSError as error:
        if draft is not None:
            Path(draft).unlink(missing_ok=True)
        raise GuideError(f"Could not write {path}: {error}") from error
    return path
