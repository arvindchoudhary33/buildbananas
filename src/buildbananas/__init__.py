import os
import sys

from dotenv import load_dotenv

from buildbananas.core.settings import SettingsError, read_settings
from buildbananas.ui.app import BuildBananasApp


def main() -> None:
    load_dotenv()
    try:
        settings = read_settings(os.environ)
    except SettingsError as error:
        sys.exit(str(error))
    BuildBananasApp(
        settings.api_key,
        settings.project,
        settings.repo,
        max_agents=settings.max_agents,
    ).run()
