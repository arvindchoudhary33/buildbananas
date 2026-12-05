import json
from pathlib import Path

from conftest import job

from buildbananas.services.chat import History, Notice
from buildbananas.services.steer import READ, JobSteer
from buildbananas.state.job_files import EVENTS_FILE, job_folder

ON_TIME = "2b0e8f0e-6b8a-4d1e-9d0e-3f1c2a4b5c6d"
LATE = "7c1d9e2f-3a4b-4c5d-8e6f-0a1b2c3d4e5f"


async def test_a_refused_message_is_not_marked_read(tmp_path: Path) -> None:
    folder = job_folder(tmp_path, "PRE-1")
    folder.mkdir(parents=True)
    events = [
        {"type": "steer", "id": ON_TIME, "text": "use the cache"},
        {"type": "replay", "uuid": ON_TIME},
        {"type": "steer", "id": LATE, "text": "and the docs"},
        {"type": "result", "total_cost_usd": 0.3},
        {"type": "late", "ids": [LATE]},
        # The turn claude started for it, before it was stopped.
        {"type": "replay", "uuid": LATE},
    ]
    (folder / EVENTS_FILE).write_text("".join(json.dumps(e) + "\n" for e in events))
    seen = []
    steer = JobSteer(tmp_path, "PRE-1", "design", seen.append)
    await steer.start()
    await steer.close()
    assert seen[0] == History(
        (
            "use the cache",
            Notice(READ),
            "and the docs",
            Notice(
                "Not delivered, the designer had already given its final answer: "
                "and the docs"
            ),
        )
    )
    await steer.finish(job("PRE-1", "done"))
    assert steer.cost_usd == 0.3
    assert seen[-1] == Notice(
        "The designer finished and posted its handoff. Close with q, then c chats about it."
    )


async def test_steering_follows_the_agents_context(tmp_path: Path) -> None:
    folder = job_folder(tmp_path, "PRE-1")
    folder.mkdir(parents=True)
    events = [
        {"type": "assistant", "parent_tool_use_id": None, "context_tokens": 180_000},
        {"type": "assistant", "parent_tool_use_id": "call", "context_tokens": None},
    ]
    (folder / EVENTS_FILE).write_text("".join(json.dumps(e) + "\n" for e in events))
    steer = JobSteer(tmp_path, "PRE-1", "build", lambda event: None)
    await steer.start()
    await steer.close()
    assert steer.context_tokens == 180_000


async def test_steering_says_when_the_agent_hands_off(tmp_path: Path) -> None:
    folder = job_folder(tmp_path, "PRE-1")
    folder.mkdir(parents=True)
    events = [
        {"type": "handoff", "context_tokens": 300_412},
        {"type": "continue"},
    ]
    (folder / EVENTS_FILE).write_text("".join(json.dumps(e) + "\n" for e in events))
    seen = []
    steer = JobSteer(tmp_path, "PRE-1", "build", seen.append)
    await steer.start()
    await steer.close()
    assert seen[0] == History(
        (
            Notice(
                "The builder reached 300k context, so it is writing a handoff "
                "for a fresh session."
            ),
            Notice("A fresh session continues from the handoff."),
        )
    )
