# Code map

One line per source file, written by `python scripts/codemap.py` from each file's own
docstring or first comment: change the docstring, not this file. Line counts are
rounded. Start with [AGENTS.md](../AGENTS.md) for the rules and which files belong to
which kind of change.


## The bot


**`telebatch/`**

- [`telebatch/__init__.py`](../telebatch/__init__.py) · 3 lines · TeleBatch: a batch file of links in, a tidy Telegram library out.
- [`telebatch/__main__.py`](../telebatch/__main__.py) · ~100 lines · python -m telebatch [run | demo | check].
- [`telebatch/app.py`](../telebatch/app.py) · ~600 lines · Puts the pieces together and runs them, from start to clean stop.
- [`telebatch/config.py`](../telebatch/config.py) · ~500 lines · Every setting, read once from the environment (or a .env file); for the live ones that is only the default.
- [`telebatch/cookies.py`](../telebatch/cookies.py) · ~350 lines · The owner's cookie jar for yt-dlp (any site; YouTube is the usual reason)
- [`telebatch/log.py`](../telebatch/log.py) · ~100 lines · Logging that never blocks the event loop.

**`telebatch/bot/`**

- [`telebatch/bot/__init__.py`](../telebatch/bot/__init__.py) · 1 lines · The Telegram side: commands, buttons and the live status card.
- [`telebatch/bot/access.py`](../telebatch/bot/access.py) · 49 lines · Who may do what.
- [`telebatch/bot/client.py`](../telebatch/bot/client.py) · ~100 lines · Connects the Telegram client to the router.
- [`telebatch/bot/control.py`](../telebatch/bot/control.py) · ~200 lines · /control: the owner changes live settings from Telegram.
- [`telebatch/bot/handlers.py`](../telebatch/bot/handlers.py) · ~900 lines · All commands and buttons.
- [`telebatch/bot/reporter.py`](../telebatch/bot/reporter.py) · ~300 lines · Keeps one live status message per batch up to date, and one failure card.
- [`telebatch/bot/router.py`](../telebatch/bot/router.py) · ~200 lines · Commands and buttons are declared next to the code that handles them.
- [`telebatch/bot/views.py`](../telebatch/bot/views.py) · ~250 lines · Text of the messages.

**`telebatch/core/`**

- [`telebatch/core/apibatches.py`](../telebatch/core/apibatches.py) · ~250 lines · Batches sent by other programs (/api/v1, web/apiv1.py)
- [`telebatch/core/batchfile.py`](../telebatch/core/batchfile.py) · ~300 lines · Reads batch files.
- [`telebatch/core/errors.py`](../telebatch/core/errors.py) · ~100 lines · Failures with a meaning, and what to do about them.
- [`telebatch/core/eta.py`](../telebatch/core/eta.py) · ~100 lines · How long a batch still needs.
- [`telebatch/core/failkinds.py`](../telebatch/core/failkinds.py) · ~100 lines · What kind of failure is it.
- [`telebatch/core/holds.py`](../telebatch/core/holds.py) · ~50 lines · Sites that refuse this server for a while (YouTube blocking the server's IP address): their links wait, everything else goes on.
- [`telebatch/core/live.py`](../telebatch/core/live.py) · ~400 lines · Settings that change while the bot runs (/control in the bot, the Settings page on the dashboard), without a restart.
- [`telebatch/core/models.py`](../telebatch/core/models.py) · ~300 lines · The few objects everything else passes around.
- [`telebatch/core/scheduler.py`](../telebatch/core/scheduler.py) · ~950 lines · The heart of the bot: decides what runs when, and makes sure every job ends exactly once.
- [`telebatch/core/variables.py`](../telebatch/core/variables.py) · ~600 lines · Variables: named values (tokens, keys) saved once and used by name.

**`telebatch/db/`**

- [`telebatch/db/__init__.py`](../telebatch/db/__init__.py) · 1 lines · Storage of everything the bot knows.
- [`telebatch/db/apitables.py`](../telebatch/db/apitables.py) · ~150 lines · The two tables of the batch API: `api_keys` and `api_batches`.
- [`telebatch/db/integrity.py`](../telebatch/db/integrity.py) · ~350 lines · Checking and repairing the library file.
- [`telebatch/db/remote.py`](../telebatch/db/remote.py) · ~100 lines · The optional second home of the data: MongoDB.
- [`telebatch/db/schema.py`](../telebatch/db/schema.py) · ~250 lines · The SQLite schema, its triggers and its migrations.
- [`telebatch/db/sqlite.py`](../telebatch/db/sqlite.py) · ~250 lines · SQLite without blocking the event loop.
- [`telebatch/db/store.py`](../telebatch/db/store.py) · ~1150 lines · Everything the rest of the bot may ask of the database, in one place.
- [`telebatch/db/sync.py`](../telebatch/db/sync.py) · ~250 lines · Keeps SQLite and the remote (MongoDB) in step, in the background.

**`telebatch/postprocess/`**

- [`telebatch/postprocess/__init__.py`](../telebatch/postprocess/__init__.py) · ~200 lines · Post-processing: change a finished download before it is uploaded.
- [`telebatch/postprocess/options.py`](../telebatch/postprocess/options.py) · ~50 lines · The PDF watermark's settings, as /watermark and the System page's card handle them.
- [`telebatch/postprocess/pdfmark.py`](../telebatch/postprocess/pdfmark.py) · ~250 lines · Write a text watermark on every page of a PDF, without re-rendering it.
- [`telebatch/postprocess/watermark.py`](../telebatch/postprocess/watermark.py) · 44 lines · The built-in processor: a text watermark on every page of downloaded PDFs (pdfmark.py does the work)

**`telebatch/sources/`**

- [`telebatch/sources/__init__.py`](../telebatch/sources/__init__.py) · ~100 lines · Sources: how a link becomes a file on disk.
- [`telebatch/sources/base.py`](../telebatch/sources/base.py) · ~200 lines · What a source has to provide, and what it is given to work with.
- [`telebatch/sources/direct.py`](../telebatch/sources/direct.py) · ~150 lines · Plain file links, downloaded with aiohttp: streamed, resumable, bounded.
- [`telebatch/sources/ytdlp.py`](../telebatch/sources/ytdlp.py) · ~450 lines · Streams and video pages through yt-dlp (about 1,800 sites)

**`telebatch/storage/`**

- [`telebatch/storage/__init__.py`](../telebatch/storage/__init__.py) · 25 lines · Where finished files go.
- [`telebatch/storage/local.py`](../telebatch/storage/local.py) · 41 lines · Keeps files in a folder.
- [`telebatch/storage/media.py`](../telebatch/storage/media.py) · ~100 lines · ffprobe / ffmpeg helpers: size and length of a video, one thumbnail frame, and splitting a file that is too big for Telegram.
- [`telebatch/storage/telegram.py`](../telebatch/storage/telegram.py) · ~150 lines · Uploads to a Telegram channel (through a Pyrogram-compatible client)
- [`telebatch/storage/thumbs.py`](../telebatch/storage/thumbs.py) · ~150 lines · Default thumbnails: one for videos (and audio), one for documents, set by the owner and used for every upload of somebody who has no /thumb of their own.

**`telebatch/utils/`**

- [`telebatch/utils/aio.py`](../telebatch/utils/aio.py) · 24 lines · asyncio helpers.
- [`telebatch/utils/cache.py`](../telebatch/utils/cache.py) · ~100 lines · Two bounded in-memory caches.
- [`telebatch/utils/clock.py`](../telebatch/utils/clock.py) · ~150 lines · One clock for everything people read.
- [`telebatch/utils/hlsgaps.py`](../telebatch/utils/hlsgaps.py) · ~450 lines · Pieces an HLS server no longer has, and a copy of the playlist without them.
- [`telebatch/utils/host.py`](../telebatch/utils/host.py) · ~100 lines · Where TeleBatch runs, and what is worth knowing there.
- [`telebatch/utils/jsruntime.py`](../telebatch/utils/jsruntime.py) · ~200 lines · JavaScript runtimes for yt-dlp.
- [`telebatch/utils/masking.py`](../telebatch/utils/masking.py) · ~100 lines · Hide secrets in anything shown, stored for showing, or logged.
- [`telebatch/utils/net.py`](../telebatch/utils/net.py) · ~100 lines · Outgoing HTTP with a guard against server-side request forgery.
- [`telebatch/utils/proc.py`](../telebatch/utils/proc.py) · ~150 lines · Run external programs without ever blocking the event loop.
- [`telebatch/utils/system.py`](../telebatch/utils/system.py) · ~200 lines · What the machine looks like: memory of the bot AND its children, disk, CPU, the bot's own work folder, and when the platform restarts it next.
- [`telebatch/utils/text.py`](../telebatch/utils/text.py) · 47 lines · Small text helpers shared by the bot and the dashboard.
- [`telebatch/utils/winjob.py`](../telebatch/utils/winjob.py) · ~50 lines · Windows: every program TeleBatch starts ends with it.

**`telebatch/web/`**

- [`telebatch/web/api.py`](../telebatch/web/api.py) · ~650 lines · The JSON API of the dashboard.
- [`telebatch/web/apikeys.py`](../telebatch/web/apikeys.py) · ~200 lines · API keys for other programs (docs/API.md, "Batch API for your programs")
- [`telebatch/web/apiv1.py`](../telebatch/web/apiv1.py) · ~350 lines · /api/v1: the batch API for other programs.
- [`telebatch/web/clear.py`](../telebatch/web/clear.py) · ~100 lines · Clear the queue, the failure log, the history or the bot log: for one user or for everyone.
- [`telebatch/web/security.py`](../telebatch/web/security.py) · ~100 lines · Sign-in, sessions, brute-force brake and response headers.
- [`telebatch/web/server.py`](../telebatch/web/server.py) · ~200 lines · The dashboard: a small aiohttp server in the bot's own process.
- [`telebatch/web/share.py`](../telebatch/web/share.py) · ~550 lines · Share a dashboard page as a link that TeleBatch serves itself.
- [`telebatch/web/sharepage.py`](../telebatch/web/sharepage.py) · ~400 lines · Pages shared as links: one self-contained HTML file in the dashboard's look.

## Dashboard pages and assets

- [`telebatch/web/login.html`](../telebatch/web/login.html) · 30 lines · Sign in · TeleBatch.
- [`telebatch/web/shell.html`](../telebatch/web/shell.html) · ~50 lines · TeleBatch.
- [`telebatch/web/static/app.css`](../telebatch/web/static/app.css) · ~350 lines · TeleBatch dashboard.
- [`telebatch/web/static/js/apikeys.js`](../telebatch/web/static/js/apikeys.js) · ~100 lines · System page: API keys for other programs and the batches they sent (docs/API.md, "Batch API for your programs")
- [`telebatch/web/static/js/charts.js`](../telebatch/web/static/js/charts.js) · ~250 lines · Charts without a library.
- [`telebatch/web/static/js/cookies.js`](../telebatch/web/static/js/cookies.js) · ~100 lines · The cookie jar card on the System page.
- [`telebatch/web/static/js/core.js`](../telebatch/web/static/js/core.js) · ~300 lines · Shared by every page.
- [`telebatch/web/static/js/failed.js`](../telebatch/web/static/js/failed.js) · ~100 lines · Failed page: every failure with its reason, grouped by kind, failures per day; retry, share, clear.
- [`telebatch/web/static/js/history.js`](../telebatch/web/static/js/history.js) · 49 lines · History page: how every file ended (uploaded, known, failed, cancelled); search, share, clear.
- [`telebatch/web/static/js/library.js`](../telebatch/web/static/js/library.js) · ~150 lines · Library page: batches and their files; search, rename, lock, export, send to Telegram.
- [`telebatch/web/static/js/login.js`](../telebatch/web/static/js/login.js) · 20 lines · The sign-in form of login.html.
- [`telebatch/web/static/js/logs.js`](../telebatch/web/static/js/logs.js) · ~50 lines · Logs page: the live log (masked by the server); filter, copy, share, clear.
- [`telebatch/web/static/js/main.js`](../telebatch/web/static/js/main.js) · ~150 lines · The dashboard shell: page switching without reloads, side panel, accent picker, command palette.
- [`telebatch/web/static/js/queue.js`](../telebatch/web/static/js/queue.js) · ~550 lines · Queue page: running batches live, + New batch, time left, the Remaining list, charts, restart countdown.
- [`telebatch/web/static/js/settings.js`](../telebatch/web/static/js/settings.js) · ~150 lines · Settings page: the live settings by group; a change applies at once.
- [`telebatch/web/static/js/system.js`](../telebatch/web/static/js/system.js) · ~150 lines · System page: health, sync and backups, restart, cookies, variables, API keys, default thumbnails, shared links.
- [`telebatch/web/static/js/theme.js`](../telebatch/web/static/js/theme.js) · 8 lines · Runs before the first paint, so the saved look never flashes.
- [`telebatch/web/static/js/vars.js`](../telebatch/web/static/js/vars.js) · ~100 lines · The Variables tile of the System page: the shared variables.
- [`telebatch/web/static/js/watermark.js`](../telebatch/web/static/js/watermark.js) · ~200 lines · The PDF watermark card of the System page: its settings, and previews drawn with the same sums as telebatch/postprocess/pdfmark.py (_content, _draw)

## Your own sources

- [`plugins/_example.py`](../plugins/_example.py) · ~50 lines · A template for your own source.

## Maintenance scripts

- [`scripts/codemap.py`](../scripts/codemap.py) · ~150 lines · Write docs/CODEMAP.md: one line per source file, from its own docstring or first comment.

## Deploy scripts

- [`deploy/entrypoint.sh`](../deploy/entrypoint.sh) · 22 lines · Sites change often and old yt-dlp versions stop working, so the newest one is fetched on every start, next to the one in the image (which stays as the fallba…
- [`deploy/linux/install.sh`](../deploy/linux/install.sh) · ~200 lines · Installs TeleBatch as a systemd service on Ubuntu or Debian, or brings an existing install up to date.
- [`deploy/linux/update.sh`](../deploy/linux/update.sh) · 37 lines · Brings an install from deploy/linux/install.sh up to date: the newest code (git pull), the newest yt-dlp and packages, then a restart.
- [`deploy/termux/install.sh`](../deploy/termux/install.sh) · ~150 lines · Sets TeleBatch up in Termux on an Android phone, or brings it up to date.
- [`deploy/windows/autostart.ps1`](../deploy/windows/autostart.ps1) · ~100 lines · Starts TeleBatch with Windows and keeps it running after you sign out of Remote Desktop.
- [`deploy/windows/install.ps1`](../deploy/windows/install.ps1) · ~200 lines · Sets TeleBatch up on Windows: a VPS you reach over Remote Desktop, or your own PC.
- [`deploy/windows/start.ps1`](../deploy/windows/start.ps1) · ~100 lines · Runs TeleBatch in this window and starts it again if it stops with an error.
- [`deploy/windows/run.bat`](../deploy/windows/run.bat) · 6 lines · Starts TeleBatch: double-click it, or "run.bat demo", "run.bat check".
- [`deploy/telebatch.service`](../deploy/telebatch.service) · 28 lines · systemd unit for a server without Docker.
- [`deploy/caddy/Caddyfile`](../deploy/caddy/Caddyfile) · 9 lines · HTTPS for the dashboard: docker compose --profile https up -d with DOMAIN=bot.example.com and TRUST_PROXY=true in .env, and the domain's DNS pointing at this…
