"""Each role's guide to the project: how this project is designed, built and checked.

They live in the project repo, under `.buildbananas/`. A stage agent and a task
chat get their role's guide in their brief; without one, they work the project
out from the repo.
"""

from pathlib import Path

from buildbananas.core.models import ROLES
from buildbananas.services.project_files import (
    PROJECT_FOLDER,
    ProjectFileError,
    project_file,
    write_project_file,
)

GUIDES_FOLDER = PROJECT_FOLDER
GUIDE_ROLES = tuple(ROLES.values())


class GuideError(Exception):
    pass


def guide_path(repo: str, role: str) -> Path:
    return project_file(repo, f"{role}.md")


def read_guide(repo: str, role: str) -> str | None:
    """The role's guide, or None when there is none or it cannot be read."""
    try:
        text = guide_path(repo, role).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return text.strip() or None


def write_guide(repo: str, role: str, text: str) -> Path:
    if role not in GUIDE_ROLES:
        raise GuideError(f"No such role: {role} (one of {', '.join(GUIDE_ROLES)})")
    path = guide_path(repo, role)
    try:
        write_project_file(path, text.strip() + "\n")
    except ProjectFileError as error:
        raise GuideError(str(error)) from error
    return path
