import os
import sys
from pathlib import Path


def main() -> None:
    # Imported here so `python -m buildbananas.job` does not load Textual.
    from buildbananas.ui.app import BuildBananasApp

    # bananad holds the project: its Linear key, settings and workflow are bananad's.
    path = os.environ.get("BUILDBANANAS_REPO") or os.getcwd()
    app = BuildBananasApp(
        os.path.abspath(path), folder=Path(path).name or "buildbananas"
    )
    app.run()
    sys.exit(app.return_code or 0)
