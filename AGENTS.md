# Notes for AI assistants

Read `docs/ARCHITECTURE.md` ("Rules worth keeping") and `docs/DATABASE.md` before
changing the scheduler or the database. Run `python -m pytest` and `python -m ruff check .`.

- One event loop: nothing in a coroutine may block. Database work through `Database`,
  files through `utils/aio.in_thread`, programs through `utils/proc.run`.
- A job ends only through `Scheduler._close`, before any await. While `_stopping`,
  nothing is settled. `_close` also credits the time left (once per job; work never goes
  back, see `core/eta.py`) and appends failures to `run.failures`.
- Workers never send Telegram messages. Failures are shown by the reporter on the run's
  one failure card (no links on it; the links go only into the private `.txt`).
- Post-processing (`postprocess/`) is a stage of its own (`State.PROCESSING`, stage
  `processing`): a file is ready for upload only after it, and it never fails a file
  (`Skipped` or any error → the original is uploaded). Write results beside the original,
  check them, then `os.replace`. pikepdf is optional: import it only inside the function
  that needs it. The watermark's values are live settings (group "PDF watermark");
  `/watermark`, `/api/postprocess` and the System page's card change them through
  `postprocess/options.py` → `LiveSettings`, never by writing kv rows themselves.
- `asyncio.timeout`, not `wait_for`.
- Nothing connects to the database before `Database.open()` (work waits, then raises
  `NotReady`); `install_file()` and `repair()` run only before it. Queue rows carry
  `owner` (`Store.boot_id`): a resume takes only rows of earlier processes.
- A `Deferred` (a site refusing the server, docs/YOUTUBE.md) ends nothing: never count,
  record, retry or fail it; held jobs come back only through `_unhold` (its own timer).
- Cookie values are never logged, returned or echoed: `cookies.describe()` gives counts
  and dates only.
- Merging data is additive; deletions are rows marked `deleted`.
- No aggregates over `files` / `batch_items` in a request; use `batch_stats`.
- Settings only through `config.py`; no default credentials; secrets never in logs,
  backups or messages.
- Live settings (limits, slots, timeouts, …): a new one is a field on `Settings` plus ONE
  `Setting(...)` line in `config.TUNABLES` (its env var, range, unit, help). Read it where
  it is used as `app.settings.X` / `ctx.settings.X` (a `Runtime`: live value over env),
  once per decision; never copy it into a constant, default argument or `__init__`
  attribute. Something that must react at once (resize, re-level) registers
  `app.live.on_change(key, cb)`; `cb` is quick and never blocks. Credentials, ids, chats,
  paths, Mongo, host/port and dashboard secrets stay env-only (`app.env`).
  `web=False` keeps a setting off the dashboard (then only `/control` shows it).
- Bot commands live in `bot/*.py` with `@command` / `@button`; a new module must be
  imported in `bot/client.py` (that import registers it). Button data ≤ 64 bytes, no state.
- Bot texts are HTML: escape everything. Dashboard: `esc()` everything. A reply that can
  be longer than a message goes through `router.send_long` (head + the full text as .txt).
- Batch files are read only by `core/batchfile.parse_batch` (in a thread) and started only
  through `Scheduler.submit_many` (all batches of a file at once); an `/api/v1` request is
  one batch (`ApiBatches.submit` → `Scheduler.submit` with its tag). A link in several
  batches stays one job per batch; the scheduler fetches it once. Format: docs/BATCH_FILES.md.
- Variables (`core/variables.py`, docs/VARIABLES.md): a link's `{{NAME}}` is filled in only
  in `Scheduler._fetch` into `FetchContext.url`; `job.url`, the queue, failures and the
  library keep the placeholder. Never log, return or store a value: panels get
  `describe()`, and text that is logged or shown goes through `utils.masking.mask` (one
  masker: deployment secrets + the variables' `redact`). Values go only to their listed
  domains (headers checked per redirect hop); re-pointing a saved value needs the value.
  Variables are `secret:vars*` kv rows (never in a backup); don't move them into `user:<id>`.
- `/api/v1` (programs, `web/apiv1.py`) takes only a key in a header; the dashboard's `/api/*`
  only the session. API keys: only their SHA-256 is stored; the key appears in exactly one
  answer and never in a log, message or backup. API batch counts live in `store._event`
  (`_count_api`); a new way of recording an outcome must count through it too.
- Missing HLS pieces (`utils/hlsgaps.py`, `sources/ytdlp.py`): looked for only after a run
  stopped at a 404/410 piece; only 404/410 is "gone"; the copy gets explicit IVs after a
  gap; `--enable-file-urls` only for that checked copy, run in a fresh `gapfree/` folder;
  the look-up sends the variables' headers (`ctx.headers_for`), the second run the same
  header config. `MISSING_PIECES_MAX_PERCENT` is live: read it when it is used.
  `python -m pytest tests/test_hlsgaps.py` (needs ffmpeg).
- Shared pages (`/s/`): one builder per page in `web/share.py`, made only from the helpers
  in `web/sharepage.py`, which mask and escape every value as it goes in. Never mask the
  finished page; never put in settings values, cookies, keys, user ids, or source links
  the person did not ask for. No third-party paste service.
- Chart colours come from what a thing is (`data-stage`, `data-k` from
  `failkinds.colour()`), never from its position in a chart (`static/js/charts.js`).
  A file's stage is decided only by `core/models.py` `stage_of` (sent as `stage`); a new
  stage goes into `STAGES` there, `core.js` and the `--k` rules of `app.css` together.
- Times are stored as Unix seconds (UTC) and the JSON API sends numbers. Text for people
  goes through `utils/clock.py` (`clock.stamp(ts)`, `clock.fmt(ts, pattern)`) or, in the
  browser, `when()` / `clockTime()` / `fullTime()` from `core.js`. Never `time.strftime`,
  `toLocaleString` or a stored, already formatted time.
- Schema changes: append ONE independent script to `MIGRATIONS` (`db/schema.py`); never edit,
  reorder or remove an old one. A new synced table ends its script with
  `outbox_triggers("name")` and goes into `SYNCED` (and `LIBRARY` if backups carry it).
  Recipe: docs/DATABASE.md "Changing the schema"; check: `python -m pytest tests/test_schema.py`.
- Deploy scripts (docs/DEPLOY.md): `deploy/linux`, `deploy/termux` are bash with
  `set -euo pipefail`, executable in git, safe to run twice; every `deploy/**/*.sh` is
  shellcheck-clean. `deploy/windows/*.ps1` run on Windows PowerShell 5.1: ASCII only, CRLF
  (`.gitattributes`), no `&&`/`??`/ternary. `python -m pytest tests/test_deploy.py` checks them.
- Platform: test for `sys.platform == "win32"`, never `== "linux"` (Termux says `"android"`).
  Hosting hints live in `utils/host.py`; `utils/system.py` numbers never raise. JavaScript
  runtimes for yt-dlp are looked for only in `utils/jsruntime.py` (`cookies.tools()` reads it).
