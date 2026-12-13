# Notes for AI assistants

Read `docs/ARCHITECTURE.md` ("Rules worth keeping") and `docs/DATABASE.md` before
changing the scheduler or the database. Run `python -m pytest` and `ruff check .`.

- One event loop: nothing in a coroutine may block. Database work through `Database`,
  files through `utils/aio.in_thread`, programs through `utils/proc.run`.
- A job ends only through `Scheduler._close`, before any await. While `_stopping`,
  nothing is settled.
- `asyncio.timeout`, not `wait_for`.
- Nothing connects to the database before `Database.open()` (work waits, then raises
  `NotReady`); `install_file()` and `repair()` run only before it. Queue rows carry
  `owner` (`Store.boot_id`): a resume takes only rows of earlier processes.
- Merging data is additive; deletions are rows marked `deleted`.
- No aggregates over `files` / `batch_items` in a request; use `batch_stats`.
- Settings only through `config.py`; no default credentials; secrets never in logs,
  backups or messages.
- Bot texts are HTML: escape everything. Dashboard: `esc()` everything.
- Times are stored as Unix seconds (UTC) and the JSON API sends numbers. Text for people
  goes through `utils/clock.py` (`clock.stamp(ts)`, `clock.fmt(ts, pattern)`) or, in the
  browser, `when()` / `clockTime()` / `fullTime()` from `core.js`. Never `time.strftime`,
  `toLocaleString` or a stored, already formatted time.
- Schema changes: append ONE independent script to `MIGRATIONS` (`db/schema.py`); never edit,
  reorder or remove an old one. A new synced table ends its script with
  `outbox_triggers("name")` and goes into `SYNCED` (and `LIBRARY` if backups carry it).
  Recipe: docs/DATABASE.md "Changing the schema"; check: `python -m pytest tests/test_schema.py`.
