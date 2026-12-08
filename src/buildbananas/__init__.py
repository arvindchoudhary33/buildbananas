import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from buildbananas.core.settings import SettingsError, read_settings
from buildbananas.core.workflow import ConfigError
from buildbananas.services.config import read_workflow
from buildbananas.services.worktree import main_worktree


def main() -> None:
    # Imported here so `python -m buildbananas.job` does not load Textual.
    from buildbananas.ui.app import BuildBananasApp

    load_dotenv()
    try:
        settings = read_settings(os.environ)
        repo = settings.repo or asyncio.run(main_worktree(os.getcwd()))
        chosen = read_workflow(repo)
    except (SettingsError, ConfigError) as error:
        sys.exit(str(error))
    BuildBananasApp(
        settings.api_key,
        chosen,
        repo,
        stall_minutes=settings.stall_minutes,
        chat_budget_usd=settings.chat_budget_usd,
        folder=Path(repo or os.getcwd()).name or "buildbananas",
    ).run()
