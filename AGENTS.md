# AGENTS.md: working on TeleBatch

For AI coding assistants (and people in a hurry). Read this file first: it is meant to
replace reading the repository. Open only the files the task needs:

* **Which file does what:** [docs/CODEMAP.md](docs/CODEMAP.md), one line per source file.
* **Which files for which change:** the table below.
* **Why the rules exist:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) ("Rules worth
  keeping") and [docs/DATABASE.md](docs/DATABASE.md). Read them only for scheduler or
  database work.

## In 30 seconds

A Telegram bot gets a batch file of links. It downloads them (direct HTTP, yt-dlp or
plugin sources), post-processes them if that is enabled, uploads them to a storage chat
and records them in a library. Under the hood:

* **One Python process, one asyncio loop:** bot (Pyrogram fork `pyrotgfork`) + aiohttp
  dashboard + `/api/v1`.
* **Storage:** SQLite (WAL, one writer thread) is the truth. MongoDB is an optional mirror
  fed by an outbox. Telegram backups are pinned.
* **Entry:** `python -m telebatch [run|demo|check]` → `telebatch/__main__.py` → `app.App`.
* **Demo mode:** no Telegram; files go to a folder.

## Commands

```bash
python -m pytest -q                 # whole suite, ~1 min, no network, no Telegram
python -m pytest tests/test_X.py    # one area (names below)
python -m ruff check .              # lint (ruff is pinned in requirements-dev.txt)
python scripts/codemap.py           # after adding/removing/renaming a file or changing its docstring
python -m telebatch demo            # http://localhost:8080, admin / demo, files in demo-data/storage
python -m telebatch check           # what is missing on this machine
```

## Where to make a change

| Task | Open | Test |
|---|---|---|
| New download source / site | `plugins/_example.py`, `sources/base.py`, docs/ADDING_A_SOURCE.md | `test_sources.py` |
| yt-dlp options, YouTube | `sources/ytdlp.py`, `cookies.py`, `core/holds.py`, `utils/jsruntime.py` | `test_sources.py`, `test_cookies.py`, `test_holds.py` |
| Live setting (limit, slot, timeout) | `config.py` (`Settings` + one `Setting(...)` in `TUNABLES`), `.env.example`, docs/CONFIGURATION.md | `test_live.py` |
| Env-only setting (credentials, paths) | `config.py` `from_env`, `.env.example`, `app.json`, `render.yaml` | `test_deploy.py` |
| Bot command or button | `bot/handlers.py` (or a new `bot/*.py` imported in `bot/client.py`), texts in `bot/views.py` | `test_bot.py` |
| Live status / failure card | `bot/reporter.py`, `core/eta.py`, `core/failkinds.py` | `test_eta.py`, `test_failkinds.py` |
| Batch file format | `core/batchfile.py`, docs/BATCH_FILES.md | `test_text.py`, `test_bot.py` |
| Queue, slots, retries, job states | `core/scheduler.py`, `core/models.py`, `core/errors.py` | `test_scheduler.py` |
| Dashboard page | `web/static/js/<page>.js`, `web/api.py` (its JSON), `web/static/app.css` | `test_dashboard.py`, `test_web.py` |
| Dashboard API route | `web/api.py` (session); programs' API: `web/apiv1.py`, `core/apibatches.py` | `test_web.py`, `test_api_v1.py` |
| Shared page (`/s/`) | `web/share.py`, `web/sharepage.py` | `test_share.py` |
| Tokens in links | `core/variables.py`, `utils/masking.py`, docs/VARIABLES.md | `test_variables.py` |
| Database table / column | `db/schema.py` (append to `MIGRATIONS`), `db/store.py`, docs/DATABASE.md | `test_schema.py`, `test_database.py` |
| Backups, restore, damaged DB | `db/integrity.py`, `db/store.py`, `db/sync.py` | `test_integrity.py` |
| Upload, splitting, thumbnails | `storage/telegram.py`, `storage/media.py`, `storage/thumbs.py` | `test_bot.py`, `test_sources.py` |
| Post-processing / PDF watermark | `postprocess/` | `test_postprocess.py`, `test_pdfmark.py` |
| Missing HLS pieces | `utils/hlsgaps.py`, `sources/ytdlp.py` | `test_hlsgaps.py` (needs ffmpeg) |
| Times shown to people | `utils/clock.py`; browser: `when()` / `clockTime()` / `fullTime()` in `core.js` | `test_clock.py` |
| Deploy scripts, Docker, platforms | `deploy/`, `Dockerfile`, `utils/host.py`, docs/DEPLOY.md | `test_deploy.py`, `test_platforms.py` |

Paths are under `telebatch/` unless they start with `plugins/`, `deploy/`, `docs/` or `scripts/`.

## Don't read (noise for this work)

`docs/images/`, `LICENSE`, `demo-data/`, `data/`, `*.db*`, `.venv/`, `__pycache__/`,
`.pytest_cache/`, `.ruff_cache/`. Tests: open only the one for your area, never all of
them. For a long file (the scheduler, `bot/handlers.py`, `web/static/js/queue.js`),
search for the function first, then read that part only.

## Rules (each one exists because breaking it broke something)

**Async and jobs**
- One event loop: nothing in a coroutine may block. Database work goes through
  `Database`, files through `utils/aio.in_thread`, programs through `utils/proc.run`.
  Use `asyncio.timeout`, not `wait_for`.
- A job ends only through `Scheduler._close`, before any await. While `_stopping`,
  nothing is settled. `_close` also credits the time left (once per job; work never
  goes back, `core/eta.py`) and appends failures to `run.failures`.
- A `Deferred` (a site refusing the server, docs/YOUTUBE.md) ends nothing: never count,
  record, retry or fail it. Held jobs come back only through `_unhold` (its own timer).
- Workers never send Telegram messages. Failures appear on the run's one failure card,
  shown by the reporter. The card has no links; links go only into the private `.txt`.
- Post-processing (`postprocess/`) is its own stage (`State.PROCESSING`):
  - a file is ready for upload only after it;
  - it never fails a file: `Skipped` or any error means the original is uploaded;
  - write the result beside the original, check it, then `os.replace`;
  - import pikepdf (optional) only inside the function that needs it;
  - watermark values change only through `postprocess/options.py` → `LiveSettings`.

**Data**
- Nothing connects to the database before `Database.open()`: work waits, then raises
  `NotReady`. `install_file()` and `repair()` run only before it.
- Queue rows carry `owner` (`Store.boot_id`): a resume takes only rows of earlier
  processes.
- Merging data only adds. A deletion is a row marked `deleted`.
- No aggregates over `files` / `batch_items` in a request: use `batch_stats`.
- Schema changes: append ONE independent script to `MIGRATIONS` (`db/schema.py`). Never
  edit, reorder or remove an old one. A new synced table:
  - ends its script with `outbox_triggers("name")`;
  - goes into `SYNCED`, and into `LIBRARY` if backups carry it.
- Batch files are read only by `core/batchfile.parse_batch` (in a thread) and started
  only through `Scheduler.submit_many`. An `/api/v1` request is one batch
  (`ApiBatches.submit` → `Scheduler.submit`). A link in several batches is one job per
  batch, fetched once.

**Settings**
- Settings come only through `config.py`. No default credentials.
- A new live setting is a field on `Settings` plus ONE `Setting(...)` line in
  `config.TUNABLES`.
  - Read it where it is used, as `app.settings.X` / `ctx.settings.X`, once per decision.
  - Never copy it into a constant, a default argument or an `__init__` attribute.
  - To react at once, register `app.live.on_change(key, cb)`; `cb` is quick and never
    blocks.
  - `web=False` keeps a setting off the dashboard (`/control` only).
- Env-only, never live: credentials, ids, chats, paths, Mongo, host/port and dashboard
  secrets (`app.env`).

**Secrets**
- Never log, return or echo a secret: cookie values, variable values, API keys, tokens.
  - Panels get `describe()` only.
  - Shown or logged text goes through `utils.masking.mask`, the one masker.
  - Variables are `secret:vars*` kv rows: never in a backup, never moved into
    `user:<id>`.
  - Values go only to their listed domains; headers are checked per redirect hop.
- API keys: only their SHA-256 is stored. The key appears in exactly one answer.
  - `/api/v1` takes a key in a header only; the dashboard's `/api/*` takes the session
    only.
  - API batch counts go through `store._event` (`_count_api`).
- A link's `{{NAME}}` is filled in only in `Scheduler._fetch` into `FetchContext.url`.
  `job.url`, the queue, failures and the library keep the placeholder.

**Bot and dashboard**
- Commands: `@command` / `@button` in `bot/*.py`. A new module must be imported in
  `bot/client.py`; that import registers it. Button data is at most 64 bytes, with no
  state.
- Bot texts are HTML: escape everything. On the dashboard, `esc()` everything.
- A reply that may be longer than one message goes through `router.send_long`.
- Shared pages (`/s/`):
  - one builder per page in `web/share.py`, made only from `web/sharepage.py` helpers,
    which mask and escape as values go in;
  - never mask the finished page;
  - never include settings values, cookies, keys, user ids, or source links nobody asked
    for.
- Chart colours come from what a thing is (`data-stage`, `data-k` from
  `failkinds.colour()`), never from its position in a chart.
- A file's stage comes only from `core/models.py` `stage_of`. A new stage goes into
  `STAGES` there, into `core.js` and into the `--k` rules of `app.css`, together.
- The dashboard has no build step and no CDN: plain ES modules under a strict CSP
  (`web/security.py`). No inline scripts.

**Times**
- Times are stored as Unix seconds (UTC), and the JSON API sends numbers.
- Text for people goes through `utils/clock.py` (`clock.stamp`, `clock.fmt`); in the
  browser, through the `core.js` helpers.
- Never `time.strftime`, `toLocaleString` or a stored, pre-formatted time.

**Downloads and platforms**
- Missing HLS pieces are looked for only after a run stopped at a 404/410 piece, and only
  404/410 counts as "gone". The fixed copy gets explicit IVs after a gap.
  `MISSING_PIECES_MAX_PERCENT` is live.
- Platform checks use `sys.platform == "win32"`, never `== "linux"` (Termux says
  `"android"`).
  - Hosting hints live in `utils/host.py`.
  - `utils/system.py` numbers never raise.
  - JavaScript runtimes are looked for only in `utils/jsruntime.py`.
- Deploy scripts:
  - `deploy/linux` and `deploy/termux`: bash, `set -euo pipefail`, executable, safe to
    run twice, shellcheck-clean.
  - `deploy/windows/*.ps1`: PowerShell 5.1, ASCII, CRLF, no `&&` / `??` / ternary.
- Nothing that gets around DRM, paywalls or access controls, and nothing written for one
  specific paid platform.

## Before you finish

1. `python -m pytest -q` and `python -m ruff check .` pass.
2. Added, removed or renamed a file, or changed its docstring? Run
   `python scripts/codemap.py`; `tests/test_codemap.py` fails otherwise.
3. Touched a setting, command, route or file format? Update its doc: CONFIGURATION,
   API, BATCH_FILES, VARIABLES or the README tables.
4. New file? Its first line is a docstring or comment saying what it is for: that line
   is its entry in the code map.
