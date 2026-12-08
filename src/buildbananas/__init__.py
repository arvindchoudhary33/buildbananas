import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from buildbananas.core.settings import SettingsError, read_settings
from buildbananas.core.workflow import ConfigError, use_workflow
from buildbananas.services.config import read_workflow


def main() -> None:
    # Imported here so `python -m buildbananas.job` does not load Textual.
    from buildbananas.ui.app import BuildBananasApp

    load_dotenv()
    try:
        settings = read_settings(os.environ)
        chosen = read_workflow(settings.repo)
    except (SettingsError, ConfigError) as error:
        sys.exit(str(error))
    use_workflow(chosen)
    BuildBananasApp(
        settings.api_key,
        chosen.project,
        settings.repo,
        team=chosen.team,
        stall_minutes=settings.stall_minutes,
        chat_budget_usd=settings.chat_budget_usd,
        folder=Path(settings.repo or os.getcwd()).name or "buildbananas",
    ).run()
