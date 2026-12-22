import pytest

from buildbananas.bananad.notify import needs_you
from buildbananas.state.store import Counts


@pytest.mark.parametrize(
    ("before", "after", "said"),
    [
        (Counts(), Counts(), None),
        (Counts(waiting=1), Counts(waiting=1), None),
        (Counts(waiting=2), Counts(waiting=1), None),
        (Counts(running=1), Counts(running=2), None),
        (Counts(), Counts(waiting=1), "1 task waiting for you"),
        (Counts(waiting=1), Counts(waiting=3), "3 tasks waiting for you"),
        (Counts(), Counts(failed=2), "2 tasks stalled or failed"),
        (
            Counts(),
            Counts(waiting=1, failed=1),
            "1 task waiting for you, 1 task stalled or failed",
        ),
        (Counts(waiting=2), Counts(waiting=1, failed=1), "1 task stalled or failed"),
    ],
)
def test_only_more_tasks_waiting_than_before_is_said(
    before: Counts, after: Counts, said: str | None
) -> None:
    assert needs_you(before, after) == said
