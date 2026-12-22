"""Desktop notifications for what starts waiting for you, through `notify-send`, so
whatever notification server the desktop runs shows them."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from buildbananas.state.store import Counts

log = logging.getLogger(__name__)

# The project's name, and what to say.
Notify = Callable[[str, str], Awaitable[None]]


def tasks(count: int) -> str:
    return "1 task" if count == 1 else f"{count} tasks"


def needs_you(before: Counts, after: Counts) -> str | None:
    """What to say when more tasks wait for you than did; None when nothing new does."""
    said = []
    if after.waiting > before.waiting:
        said.append(f"{tasks(after.waiting)} waiting for you")
    if after.failed > before.failed:
        said.append(f"{tasks(after.failed)} stalled or failed")
    return ", ".join(said) or None


async def notify_send(project: str, text: str) -> None:
    try:
        process = await asyncio.create_subprocess_exec(
            "notify-send",
            "--app-name=buildbananas",
            "--",
            project,
            text,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as failure:
        log.warning("Could not send a desktop notification: %s", failure)
        return
    if await process.wait() != 0:
        log.warning("notify-send could not show a notification for %s", project)
