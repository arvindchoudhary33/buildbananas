import json
import shlex
import subprocess

import pytest

from buildbananas import hooks
from buildbananas.core.models import Comment
from buildbananas.hooks import (
    SUMMARY_NOTE,
    compaction_settings,
    main,
    summary_comment,
)

SUMMARY = (
    "<analysis>\nthinking\n</analysis>\n\n<summary>\n1. Built the hooks.\n</summary>"
)


def command(settings: str, event: str) -> list[str]:
    return shlex.split(json.loads(settings)["hooks"][event][0]["hooks"][0]["command"])


def test_the_summary_hook_tells_compaction_what_to_keep() -> None:
    done = subprocess.run(
        command(compaction_settings("PRE-1", "builder"), "PreCompact"),
        input="{}",
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == SUMMARY_NOTE


def test_the_post_hook_says_why_it_could_not_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    done = subprocess.run(
        command(compaction_settings("PRE-1", "builder"), "PostCompact"),
        input=json.dumps({"compact_summary": SUMMARY}),
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1
    assert "LINEAR_API_KEY is not set, so the summary is not on PRE-1" in done.stderr


def test_a_session_with_no_task_only_shapes_the_summary() -> None:
    assert set(json.loads(compaction_settings())["hooks"]) == {"PreCompact"}


def test_the_comment_keeps_only_the_summary() -> None:
    assert summary_comment("builder", SUMMARY) == (
        "**[compaction]** The builder's context was compacted. Its summary:\n\n"
        "1. Built the hooks."
    )
    assert summary_comment("chat", "plain text") == (
        "**[compaction]** The chat's context was compacted. Its summary:\n\nplain text"
    )
    assert summary_comment("chat", "<summary>\n</summary>") is None


def test_the_post_hook_posts_the_summary_on_the_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[tuple[str, str, str]] = []

    async def post_summary(api_key: str, identifier: str, body: str) -> None:
        posted.append((api_key, identifier, body))

    monkeypatch.setattr(hooks, "post_summary", post_summary)
    monkeypatch.setenv("LINEAR_API_KEY", "key")
    monkeypatch.setattr(
        "sys.stdin.read", lambda *_: json.dumps({"compact_summary": SUMMARY})
    )
    main(["post-compact", "PRE-1", "designer"])
    assert posted == [("key", "PRE-1", summary_comment("designer", SUMMARY))]


def test_agents_never_see_a_compaction_summary() -> None:
    assert Comment("bb", "**[compaction]** The builder's context…", "").is_record
    assert Comment("bb", "**[operator]** stopped", "").is_record
    assert not Comment("me", "use the cache", "").is_record
