import os
import sys

from dotenv import load_dotenv

from buildbananas.ui.app import BuildBananasApp

DEFAULT_PROJECT = "Agent Workflow Harness"


def main() -> None:
    load_dotenv()
    api_key = os.environ.get("LINEAR_API_KEY")
    if not api_key:
        sys.exit(
            "LINEAR_API_KEY is not set. "
            "Create one at https://linear.app/settings/account/security"
        )
    project = os.environ.get("BUILDBANANAS_PROJECT", DEFAULT_PROJECT)
    repo = os.environ.get("BUILDBANANAS_REPO")
    BuildBananasApp(api_key, project, repo).run()
