"""Each role's guide to the project, in the repo's `.buildbananas/` folder."""

import os
import stat
from pathlib import Path

import pytest

from buildbananas.services.guides import (
    GuideError,
    guide_path,
    read_guide,
    write_guide,
)


def test_a_project_without_guides_has_none(tmp_path: Path) -> None:
    assert read_guide(str(tmp_path), "builder") is None
    (tmp_path / ".buildbananas").mkdir()
    (tmp_path / ".buildbananas" / "builder.md").write_text("  \n")
    assert read_guide(str(tmp_path), "builder") is None


def test_a_written_guide_reads_back_as_a_project_file(tmp_path: Path) -> None:
    path = write_guide(str(tmp_path), "verifier", "\n# Checks\n\nuv run pytest\n\n")
    assert path == guide_path(str(tmp_path), "verifier")
    assert path.read_text() == "# Checks\n\nuv run pytest\n"
    assert read_guide(str(tmp_path), "verifier") == "# Checks\n\nuv run pytest"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    write_guide(str(tmp_path), "verifier", "uv run pytest -q")
    assert read_guide(str(tmp_path), "verifier") == "uv run pytest -q"
    assert sorted(p.name for p in path.parent.iterdir()) == ["verifier.md"]


def test_only_the_three_roles_have_guides(tmp_path: Path) -> None:
    with pytest.raises(GuideError, match="No such role: tester"):
        write_guide(str(tmp_path), "tester", "text")
    assert not (tmp_path / ".buildbananas").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_a_failed_write_says_why_and_leaves_nothing(tmp_path: Path) -> None:
    folder = tmp_path / ".buildbananas"
    folder.mkdir()
    (folder / "builder.md").write_text("old\n")
    folder.chmod(0o500)
    try:
        with pytest.raises(GuideError, match="Could not write"):
            write_guide(str(tmp_path), "builder", "new")
    finally:
        folder.chmod(0o700)
    assert sorted(p.name for p in folder.iterdir()) == ["builder.md"]
    assert read_guide(str(tmp_path), "builder") == "old"
