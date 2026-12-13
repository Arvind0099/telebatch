# Notes for AI assistants

Read `docs/ARCHITECTURE.md` ("Rules worth keeping") and `docs/DATABASE.md` before
changing the scheduler or the database. Run `python -m pytest` and `ruff check .`.

- One event loop: nothing in a coroutine may block. Database work through `Database`,
  files through `utils/aio.in_thread`, programs through `utils/proc.run`.
- A job ends only through `Scheduler._close`, before any await. While `_stopping`,
  nothing is settled.
- `asyncio.timeout`, not `wait_for`.
- Merging data is additive; deletions are rows marked `deleted`.
- No aggregates over `files` / `batch_items` in a request; use `batch_stats`.
- Settings only through `config.py`; no default credentials; secrets never in logs,
  backups or messages.
- Bot texts are HTML: escape everything. Dashboard: `esc()` everything.
- Schema changes: append to `MIGRATIONS`, never edit an old one.
