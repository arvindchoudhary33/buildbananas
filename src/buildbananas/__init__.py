import asyncio
import os
import sys
from pathlib import Path


def main() -> None:
    # Imported here so `python -m buildbananas.job` does not load Textual.
    from buildbananas.services.worktree import main_worktree
    from buildbananas.ui.app import BuildBananasApp

    # bananad holds the project: its Linear key, settings and workflow are bananad's.
    path = os.path.abspath(os.environ.get("BUILDBANANAS_REPO") or os.getcwd())
    # In a repo, its board shows first; anywhere else, the list of every project.
    in_repo = asyncio.run(main_worktree(path)) is not None
    app = BuildBananasApp(
        path if in_repo else None, folder=Path(path).name or "buildbananas"
    )
    app.run()
    sys.exit(app.return_code or 0)
