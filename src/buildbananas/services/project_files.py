"""Files buildbananas keeps in the project repo, under `.buildbananas/`.

They are reviewed and committed like code.
"""

import os
import tempfile
from pathlib import Path

PROJECT_FOLDER = ".buildbananas"


class ProjectFileError(Exception):
    pass


def project_file(repo: str, name: str) -> Path:
    return Path(repo) / PROJECT_FOLDER / name


def write_project_file(path: Path, text: str) -> None:
    """Replace the file in one step, so nothing ever reads half of it."""
    draft: str | None = None
    try:
        path.parent.mkdir(exist_ok=True)
        descriptor, draft = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text)
        # A project file, committed like any other: not mkstemp's owner-only mode.
        os.chmod(draft, 0o644)
        os.replace(draft, path)
    except OSError as error:
        if draft is not None:
            Path(draft).unlink(missing_ok=True)
        raise ProjectFileError(f"Could not write {path}: {error}") from error
