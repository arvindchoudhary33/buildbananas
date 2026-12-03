from pathlib import Path

from buildbananas.core.jobs import Steer
from buildbananas.state.job_files import (
    INBOX_FILE,
    append_steer,
    job_folder,
    read_steers,
)

FIRST = Steer("2b0e8f0e-6b8a-4d1e-9d0e-3f1c2a4b5c6d", "use the cache")
SECOND = Steer("7c1d9e2f-3a4b-4c5d-8e6f-0a1b2c3d4e5f", "and keep it short")


def test_messages_are_read_once_and_in_order(tmp_path: Path) -> None:
    job_folder(tmp_path, "PRE-1").mkdir(parents=True)
    assert read_steers(tmp_path, "PRE-1", 0) == ([], 0)
    append_steer(tmp_path, "PRE-1", FIRST)
    steers, offset = read_steers(tmp_path, "PRE-1", 0)
    assert steers == [FIRST]
    append_steer(tmp_path, "PRE-1", SECOND)
    assert read_steers(tmp_path, "PRE-1", offset)[0] == [SECOND]


def test_half_a_line_waits_and_bad_lines_are_skipped(tmp_path: Path) -> None:
    folder = job_folder(tmp_path, "PRE-1")
    folder.mkdir(parents=True)
    path = folder / INBOX_FILE
    path.write_text(
        'not json\n{"id": "nope", "text": "x"}\n{"id": 7, "text": "x"}\n'
        f'{{"id": "{FIRST.id}", "text": "  "}}\n{{"id": "{FIRST.id}", "te'
    )
    steers, offset = read_steers(tmp_path, "PRE-1", 0)
    assert steers == []
    with open(path, "a") as inbox:
        inbox.write(f'xt": "{FIRST.text}"}}\n')
    assert read_steers(tmp_path, "PRE-1", offset)[0] == [FIRST]
