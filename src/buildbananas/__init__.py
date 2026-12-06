import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from buildbananas.core.settings import SettingsError, read_settings


def main() -> None:
    # Imported here so `python -m buildbananas.job` does not load Textual.
    from buildbananas.ui.app import BuildBananasApp

    load_dotenv()
    try:
        settings = read_settings(os.environ)
    except SettingsError as error:
        sys.exit(str(error))
    BuildBananasApp(
        settings.api_key,
        settings.project,
        settings.repo,
        stall_minutes=settings.stall_minutes,
        chat_budget_usd=settings.chat_budget_usd,
        folder=Path(settings.repo or os.getcwd()).name or "buildbananas",
    ).run()
