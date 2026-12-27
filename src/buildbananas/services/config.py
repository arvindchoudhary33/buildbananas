"""The project's `.buildbananas/config.toml`: its Linear team, project and statuses."""

from pathlib import Path

from buildbananas.core.workflow import (
    ConfigError,
    Workflow,
    parse_config,
    render_config,
)
from buildbananas.services.project_files import (
    PROJECT_FOLDER,
    ProjectFileError,
    project_file,
    write_project_file,
)

CONFIG_NAME = "config.toml"
CONFIG_FILE = f"{PROJECT_FOLDER}/{CONFIG_NAME}"


def config_path(repo: str) -> Path:
    return project_file(repo, CONFIG_NAME)


def is_linked(repo: str) -> bool:
    """Whether the repo has said which Linear project it belongs to."""
    return config_path(repo).is_file()


def read_workflow(repo: str | None) -> Workflow:
    """The repo's workflow; the defaults when there is no repo or no config file."""
    if not repo:
        return Workflow()
    path = config_path(repo)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Workflow()
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"Could not read {path}: {error}") from error
    try:
        return parse_config(text)
    except ConfigError as error:
        raise ConfigError(f"{path}: {error}") from error


def write_config(repo: str, chosen: Workflow) -> Path:
    path = config_path(repo)
    try:
        write_project_file(path, render_config(chosen))
    except ProjectFileError as error:
        raise ConfigError(str(error)) from error
    return path
