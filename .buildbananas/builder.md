# Building in buildbananas

## Setup and checks
- Use uv: `uv run ...`. Python 3.12+.
- Before handing off, all of these must pass:
  - `uv run ruff check`
  - `uv run ruff format --check` (run `uv run ruff format` to fix)
  - `uv run pytest`
- There is no type checker. Still annotate every function, as the rest of the code does.
- Ruff rules: E, F, UP, B, SIM, I, ASYNC, RUF; E501 is off.

## How code is written here
- Small frozen dataclasses for data (`core/models.py`, `core/jobs.py`). Each module defines its own `XxxError(Exception)` and raises it with `raise ... from error` (as `GuideError` and `WriteError` do).
- Reuse what exists instead of rewriting it: `state/files.py` (`read_json`, `write_json`, `project_folder`, `xdg_folder`), the constants in `core/models.py`, the command registry in `core/commands.py`, `_all_nodes` and `graphql` in `services/linear.py`, and the `CHECKS:`/`COMMIT:` parsing in `core/build_report.py`.
- Write data and state files atomically (tempfile in the same folder, then `os.replace`), never in place. Job logs and event streams are appended in place on purpose.
- Keep the layering: no Textual or `ui` imports in `core`, `state`, `services` or `job.py`.
- Naming: plain words, no abbreviations (`issue`, `comments`, `error`). Private helpers start with `_`. Constants go at module top in UPPER_CASE.
- Comments and docstrings explain *why*, in short plain sentences, and module docstrings say what the module is for. Don't add comments that repeat the code.
- Size: don't grow `ui/app.py` (~2,000 lines) or the other big modules; add a widget or module instead.
- Use `# fmt: skip` only for hand-aligned tables (see `tests/conftest.py`, `GIT_WRITES` in `services/runner.py`).

## Tests
- One file per module: `tests/test_<module>.py`. pytest-asyncio runs in auto mode, so plain `async def test_...` works.
- Fake the outside world with `monkeypatch` (see `tests/test_linear.py`). Use the `make_app` and `wait_for` helpers in `tests/conftest.py` for the app, and `tests/sdk_fakes.py` or `tests/fixtures/fake_claude.py` for agents.
- Name tests as sentences: `test_fetch_issues_follows_every_page`.
- When the layout changes, check the screenshots and update them with `uv run pytest --snapshot-update`. Say in your summary which snapshots changed and why.
- Commit subjects follow Conventional Commits with a scope: `fix(linear): ...`, `feat(chat): ...`.
