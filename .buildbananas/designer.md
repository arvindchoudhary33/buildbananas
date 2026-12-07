# Designing buildbananas

Python 3.12 Textual TUI that runs Claude agents through design, build and verify stages on Linear tasks. Package: `src/buildbananas/`.

## Where things belong
- `core/`: pure logic and data, with no I/O and no Textual. Models and statuses (`models.py`), the command registry (`commands.py`: every user action, with its keys, `:` name, help and confirm text), job states (`jobs.py`), stream-json parsing (`stream.py`), handoff parsing (`build_report.py`), the Log tab's transcript (`transcript.py`), settings (`settings.py`).
- `state/`: files on disk. Atomic, versioned JSON through `state/files.py` (`read_json`/`write_json`), plus the cache, store, view, job_files and chat_files modules.
- `services/`: outside effects. Linear GraphQL (`linear.py`), the agent runner and briefs (`runner.py`), stage logic (`stages.py`), background jobs (`jobs.py`), git worktrees (`worktree.py`), chat and console (`chat.py`, `console.py`), steering (`steer.py`), role guides (`guides.py`).
- `ui/`: Textual only. `app.py` wires everything; widgets live in `ui/widgets/`, keys in `ui/keys/`, theme in `ui/theme.py`.
- `job.py` is the detached background job entrypoint and must not import Textual. `hooks.py` and `session_hooks.py` are Claude hook scripts.

## Rules a design must follow
- Keep the import direction core ← state ← services ← ui. Never import `ui` or Textual from `core`, `state`, `services` or `job.py`.
- A new user action is a `Command` in `core/commands.py`. The UI binds a handler by command id, and help and which-key come from the registry. Writes (approve, reject, run, post) carry `confirm` text.
- Statuses, stages, roles and comment tags come from the constants in `core/models.py`. Don't hard-code the strings.
- Don't add to `ui/app.py`: put new UI in its own widget under `ui/widgets/` and keep its logic in a testable non-Textual module (as `ui/decide.py` and `ui/board_rows.py` do).
- New on-disk data goes through `state/files.py`: owner-only folders, atomic writes, a version field, and unreadable files treated as empty.
- Linear queries that return lists must page through `pageInfo` (see `_all_nodes` in `services/linear.py`).
- Keep designs small and split big features into numbered steps, each one buildable and testable on its own.
- Under "Files to change", name the tests too: `tests/test_<module>.py`, plus `tests/test_snapshots.py` when the layout changes.
