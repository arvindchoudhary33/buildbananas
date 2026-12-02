"""Settings from the environment, shared by the TUI and the detached job."""

from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_PROJECT = "Agent Workflow Harness"
DEFAULT_MAX_AGENTS = 3
DEFAULT_STALL_MINUTES = 10


class SettingsError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    api_key: str
    project: str
    repo: str | None
    max_agents: int
    stall_minutes: int


def read_settings(env: Mapping[str, str]) -> Settings:
    api_key = env.get("LINEAR_API_KEY")
    if not api_key:
        raise SettingsError(
            "LINEAR_API_KEY is not set. "
            "Create one at https://linear.app/settings/account/security"
        )
    return Settings(
        api_key=api_key,
        project=env.get("BUILDBANANAS_PROJECT", DEFAULT_PROJECT),
        repo=env.get("BUILDBANANAS_REPO"),
        max_agents=_positive_int(env, "BUILDBANANAS_MAX_AGENTS", DEFAULT_MAX_AGENTS),
        stall_minutes=_positive_int(
            env, "BUILDBANANAS_STALL_MINUTES", DEFAULT_STALL_MINUTES
        ),
    )


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise SettingsError(f"{name} must be a whole number above 0, got {raw!r}")
    return value
