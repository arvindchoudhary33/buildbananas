# Verifying buildbananas

## Commands (run from the worktree root, change nothing)
Always use `uv run --frozen`: a plain `uv run` can rewrite `uv.lock`, and any change to the worktree fails the verification.
1. `uv run --frozen ruff check`
2. `uv run --frozen ruff format --check`. Never run `ruff format` without `--check`.
3. `uv run --frozen pytest`. This includes the Textual snapshot tests in `tests/test_snapshots.py`. Never pass `--snapshot-update`.
- There is no type checker in this project. Don't report one as run.
- If a test fails, run it on its own (`uv run --frozen pytest tests/test_x.py::test_name`) to tell a real failure from a flaky one, and say which it was.

## What else to check
- Every changed module has tests in `tests/test_<module>.py` that would fail without the change. New behaviour needs a test.
- Changed `.raw` files under `tests/__snapshots__/` match what the design says the screen should look like. A snapshot that changed without a reason in the design is a problem.
- Layering: no `textual` or `buildbananas.ui` import in `core/`, `state/`, `services/` or `job.py`.
- New user actions are registered in `core/commands.py`, not bound ad hoc in `ui/app.py`. Writes have `confirm` text.
- Data and state files are written through `state/files.py` or atomically (job logs and event streams are appended on purpose). Linear list queries page through `pageInfo`.
- No hard-coded status, stage or tag strings where `core/models.py` has a constant.
- Errors become the module's own `XxxError` and reach the UI as a message, not a crash.
- No stray files: scratch tests (`tests/test_zz_*`, `test_tmp_*`, `test_probe_*`), `snapshot_report.html`, debug prints.
- `ui/app.py` didn't grow when the change could have gone into a widget.
