# Configuration

Settings come from environment variables; a `.env` file in the working folder is
read too (real variables win). All problems are reported together at start-up.
`python -m telebatch check` tests everything, including Telegram and MongoDB.

Tokens and keys that downloads need (a CDN token, an `Authorization` value) are not
settings: they are variables, saved while the bot runs and bound to their domains.
See [VARIABLES.md](VARIABLES.md).

## Live and env-only settings

Settings marked **live** below can be changed while the bot runs, without a
restart: with `/control` in Telegram (owners) or on the dashboard's *Settings*
page. The environment variable is then only the **default**:

* A change is checked (same ranges as the environment), stored in the database
  (kv row `setting:<key>`), and used from the next decision on. It reaches
  MongoDB and the Telegram backups with the rest of the database, so it survives
  a restart, a new server and `/restore`.
* *Back to default* (`/control <key> default`, or the ↩ button) removes the
  change; the environment's value applies again.
* While a change is stored, editing the environment variable has no effect. The
  start-up log says so: `HEAVY_SLOTS=2 from the environment is overridden by 4 …`.
* What is running is never interrupted: fewer slots let the running files
  finish and hold back new ones; a new time limit applies to the next download.

Everything else is **env-only**: Telegram credentials, owner and sudo ids, the
chats, folders, MongoDB, the dashboard's address, password and secret,
`TRUST_PROXY`, `ALLOW_PRIVATE_URLS`, `API_ENABLED`, `API_CORS_ORIGINS` and `SHARE_LINKS`. They are read once at start; changing
them at runtime would mean a new Telegram session, a new database or a new
security boundary, and none of them is ever shown on the dashboard.
`DB_CHECK_ON_START` is env-only too: it is used before the database (where live
values are kept) is opened.

Why not simply edit the environment? On Heroku, Render and most hosts a changed
variable restarts the bot, and a restart stops every running download (the queue
continues afterwards, but those files start over).

`/control` without arguments shows the panel: one button per group, then ➖ value ➕
for numbers, one button that switches on/off or cycles a choice, and ↩ for each
changed setting. `/control <key>` explains one setting; `/control <key> <value>`
sets it (`off` for a 0 that means off, a choice in any case); `/control <key> default`
resets it. The key may be written as the environment variable too
(`/control HEAVY_SLOTS 3`). Only owners see the command.

The dashboard's *Settings* page shows the same settings, one tile per group: −/+
and a number field, switches and menus. Each change is saved on its own and the
page shows what the server answered; a refused value shows why and is not kept.
The *System* page lists the main values in use and marks the changed ones.

## Required

| Name | Meaning |
|---|---|
| `API_ID`, `API_HASH` | Telegram application, from <https://my.telegram.org> |
| `BOT_TOKEN` | from @BotFather |
| `OWNER_ID` | numeric id(s) of the owner(s), separated by spaces or commas |
| `STORAGE_CHAT` | channel for the files (`-100…`); the bot must be an administrator |

## People

| Name | Default | Meaning |
|---|---|---|
| `SUDO_IDS` | – | may manage users and see every batch |
| ordinary users | – | added at runtime with `/allow`, kept in the database |

## Data

| Name | Default | Meaning |
|---|---|---|
| `DATA_DIR` | `data` | database, log, temporary files. Put it on a volume |
| `MONGO_URI` | – | turns on the MongoDB copy |
| `MONGO_DB` | `telebatch` | database name there |
| `BACKUP_CHAT` | `STORAGE_CHAT` | where backups go. The newest one is pinned; that is how a fresh server finds it |
| `BACKUP_HOURS` | `24` | **live** · 0 turns automatic backups off |
| `DB_CHECK_ON_START` | `true` | check the library file at every start (`PRAGMA quick_check`, a few seconds per GB) and repair it if it is damaged; the damaged file is kept beside it |
| `PLUGINS_DIR` | `plugins` | your own sources and processors |

## Pipeline

All **live** except `ALLOW_PRIVATE_URLS`. The range is what both the environment
and `/control` accept.

| Name | Default | Range | Meaning |
|---|---|---|---|
| `HEAVY_SLOTS` | 2 | 1–32 | videos and other big files at the same time |
| `LIGHT_SLOTS` | 4 | 1–64 | documents at the same time |
| `UPLOAD_SLOTS` | 3 | 1–32 | uploads at the same time |
| `READY_LIMIT` | 20 | 1–1000 | downloaded files that may wait for an upload; above it downloads pause |
| `FRAGMENT_CONNECTIONS` | 8 | 1–32 | pieces of one streamed (HLS/DASH) video yt-dlp fetches at once (`--concurrent-fragments`). Lower it if a site throttles or the server is short of memory |
| `ATTEMPTS` | 2 | 1–10 | tries per file; permanent errors (404, private, …) are never retried |
| `JOB_TIMEOUT_MINUTES` | 180 | 1–1440 | longest time for one download |
| `STALL_TIMEOUT_SECONDS` | 300 | 10–3600 | give up when nothing moves for this long |
| `MAX_CRASHES` | 2 | 0–10 | a file that was running through more hard crashes is given up on |
| `MAX_FILE_MB` | 0 | 0–1000000 | size limit per file, 0 = none |
| `SPLIT_MB` | 1900 | 1–3900 | files above this are split. Raise it (to 3900) only for a premium account |
| `MAX_BATCH_ITEMS` | 5000 | 1–100000 | links per batch file, all its batches together |
| `MAX_BATCH_FILE_MB` | 4 | 1–50 | size of a batch file, or of the text of a New batch on the dashboard |
| `AUTO_RESUME` | true | | continue by itself after a restart; otherwise `/resume` |
| `MISSING_PIECES_MAX_PERCENT` | 20 | 0–100 | an HLS video whose server has lost pieces is uploaded without them, up to this share of the picture or the sound; above it the file fails. 0 = never leave pieces out. See [Missing pieces](#missing-pieces) |
| `PROCESS_SLOTS` | 2 | 1–16 | files post-processed (the PDF watermark) at the same time, per lane (videos and documents separately). Waiting for or in processing counts toward `READY_LIMIT` |
| `ALLOW_PRIVATE_URLS` | false | | env-only · allow links into private networks. Only if you trust every user |

## Post-processing: the PDF watermark

A line of text on every page of downloaded PDFs. Off by default. The pages are not
re-rendered or recompressed: the mark is a small drawing on top (built-in
Helvetica-Bold, nothing embedded), so text stays searchable and a 1,000-page book
takes about a second. The file is checked before it replaces the original;
password-protected and digitally signed PDFs are left alone, and if anything goes
wrong the original is uploaded. A file counts as a PDF by its content, not its name.

It needs **pikepdf**, an optional package: `pip install -r requirements-pdf.txt`
(or the `pdf` extra). The Docker image has it unless built with
`--build-arg PDF_WATERMARK=false`. Without it PDFs are uploaded unmarked, with a
warning; `python -m telebatch check` says whether it is there. Where to install it:
[DEPLOY.md](DEPLOY.md#the-pdf-watermark-optional).

All six are **live** (group *PDF watermark*): besides `/control` and the *Settings*
page, the owner changes them with `/watermark` (on, off, text, style, colour, strength,
size, reset; buttons for style and colour) or on the *System* page's card, which shows a
preview of a page and a slide. The card saves all its changes together, after checking
every one. Changes apply to PDFs downloaded from then on. Files already in the library
are settled as *known* and stay as they are: send the batch again with "download again"
(`/settings`) to redo them.

| Name | Default | Range | Meaning |
|---|---|---|---|
| `PDF_MARK_ENABLED` | false | | write the watermark |
| `PDF_MARK_TEXT` | – | 80 characters | the text, one line. Latin letters, digits and common symbols (Windows-1252: `© ® € – “ ”` and accents are fine; Hindi, Chinese or emoji are refused). Empty: nothing is written even when enabled |
| `PDF_MARK_STYLE` | `diagonal` | | `diagonal` (corner to corner), `center`, `tiled` (repeated, at most about 300 times a page), `bottom`, `top`, `corner` (bottom right) |
| `PDF_MARK_COLOR` | `gray` | | `gray`, `black`, `red`, `blue` |
| `PDF_MARK_OPACITY` | 20 | 3–100 | strength in %: low is faint |
| `PDF_MARK_SIZE` | 100 | 25–200 | size in % of the style's own. The text is fitted to each page |

Rotated pages, cropped pages and owner-only restrictions (no printing, …) are
respected. Your own processors (a converter, a different mark) go into `plugins/`,
like sources: docs/ADDING_A_SOURCE.md.

## Dashboard

| Name | Default | Meaning |
|---|---|---|
| `ADMIN_PASSWORD` | – | at least 8 characters. Without it there is no dashboard, only `/health` |
| `ADMIN_USER` | `admin` | |
| `SECRET_KEY` | derived | signs the sessions. Changing it (or the password) signs everybody out |
| `HOST`, `PORT` | `0.0.0.0`, `8080` | |
| `PUBLIC_URL` | – | the dashboard's address: a button in `/start`, "🗂 Failed page" on failure cards (http(s) only; an address Telegram refuses, such as localhost, leaves the button out), and the address in shared links (without it: the address the dashboard was opened at) |
| `TRUST_PROXY` | false | `true` behind a proxy **you** control: the visitor's address and HTTPS are then taken from its headers |
| `SHARE_LINKS` | true | env-only · pages can be shared as links this bot serves (`/s/…`). `false` hides every Share button and makes every link answer 404 |
| `SHARE_EXPIRY` | `7d` | **live** (group *Sharing*) · what the Share dialog offers first: `1h`, `24h` or `7d` (the log: always `24h` first). Links already made keep their end |
| `SHARE_MAX_MB` | 4 | **live** (group *Sharing*) · largest shared page, 1–6. All shared links together are kept under 32 MB (compressed) and 200 links |

## API for your programs

Other programs send batches to `/api/v1` with a key made on the dashboard
(*System → API access*). Everything about it: [API.md](API.md#batch-api-for-your-programs).
The two limits are **live** (group *API*); the switch and the origins are env-only,
like the other security switches.

| Name | Default | Meaning |
|---|---|---|
| `API_ENABLED` | true | env-only · `false` turns `/api/v1` off (404). It needs the dashboard too: keys are made there |
| `API_RATE_PER_MINUTE` | 60 | **live** · requests per key and minute (1–6000); applies to the next request |
| `API_MAX_OPEN_FILES` | 20000 | **live** · files that may wait for one person before a new API batch is refused with 429; every waiting file takes memory. 0 = no limit (0–1000000) |
| `API_CORS_ORIGINS` | – | env-only · exact web origins (`https://tools.example.com`, separated by spaces or commas) whose pages may call the API. Off by default; `*` is refused. A key in a public page leaks to its visitors |

## YouTube

See [YOUTUBE.md](YOUTUBE.md); the cookies are uploaded with `/cookies` or on the dashboard.
The first two are **live** (group *YouTube*); `JS_RUNTIMES` is env-only (it can name a
program for yt-dlp to start); `DENO_DIR` belongs to the container.

| Name | Default | Meaning |
|---|---|---|
| `BLOCK_WAIT_MINUTES` | 30 | **live** · when YouTube refuses the server's IP, its links wait this long (0–240) and the rest goes on. 0: they fail at once. A wait that has begun keeps its end; the next one uses the new value |
| `YOUTUBE_FALLBACK_CLIENTS` | `tv_samsung,web_embedded` | **live** · yt-dlp player clients for the one immediate second try after such a refusal (names of letters, digits, `_` and `-`, separated by commas). `off`: no second try. Applies to the next download |
| `JS_RUNTIMES` | `auto` | env-only · the JavaScript runtime yt-dlp uses for YouTube's challenges. `auto`: whatever is installed (deno 2.3+, node 22+, QuickJS, bun; this Python's scripts folder first, then `PATH`). A list such as `node` or `node,deno` uses exactly those, each optionally with its program: `node:/opt/node/bin/node`. `none`: no JavaScript (YouTube then gives only some formats or none). The start-up log, `check`, `/cookies` and the cookie card on the *System* page say what is used. [DEPLOY.md](DEPLOY.md#javascript-for-youtube) |
| `DENO_DIR` | `/tmp/deno` | container only: deno's cache, must be writable |

## Other

| Name | Default | Meaning |
|---|---|---|
| `LOG_LEVEL` | `INFO` | **live** · `DEBUG`, `INFO`, `WARNING`, `ERROR`. The environment's level applies until the database is open |
| `TIMEZONE` | `TZ`, else `UTC` | **live** · the zone of every time people read: log lines, the dashboard, bot messages, file names. A tz database name such as `Asia/Kolkata`, `Europe/Berlin`, `America/New_York`; abbreviations like `IST` are refused (ambiguous). Stored times stay UTC, so changing it changes no data |
| `UPDATE_YTDLP` | `true` | container only: update yt-dlp on every start |
| `DYNO` | – | set by Heroku itself (`web.1`). Turns on the countdown to the next daily platform restart (24 h to 24 h 216 min after the dyno started) on the System and Queue pages and in `/stats` |

## Missing pieces

An HLS video (`.m3u8`) is made of thousands of small pieces. Old archives sometimes
lose a few: the server answers 404 or 410 for them, and the download stops there.
Then, and only then, the bot asks the server for one byte of every piece, writes a copy
of the playlist without the pieces that are gone, and downloads the video once more
from that copy. The upload says what was left out, for example "Left out 2 pieces the
server no longer has (picture: 5, 12), about 4 s. The video jumps there.", and so do
the batch summary and the history on the dashboard.

* Only a clear 404/410 counts as gone. A 403 or a timeout counts as there.
* If more than `MISSING_PIECES_MAX_PERCENT` of a track is gone, the file fails with
  "too many pieces missing on the server (n of m)". With 0 it always fails with
  "a piece of the video is missing on the server".
* The look-up sends the headers of your [variables](VARIABLES.md) (each only to its
  own domains), but no cookies. If the site's pieces need cookies, it finds nothing,
  downloads the link once more, and the file fails with the same reason.
* Links that are not a playlist (a video page, DASH `.mpd`) are not repaired; they
  fail with that reason too.

## How many slots?

| Memory | `HEAVY_SLOTS` | `LIGHT_SLOTS` | `UPLOAD_SLOTS` |
|---|---|---|---|
| 512 MB | 1 | 4 | 2–3 |
| 1 GB | 2 | 6 | 3 |
| 2 GB and more | 3–4 | 8 | 4 |

Slots are live: try a value with `/control` or the *Settings* page and watch
memory on the *System* page before you put it in the environment.

With the PDF watermark on, up to `PROCESS_SLOTS` PDFs per lane are open at once (4 with
the default 2), each taking some memory: on 512 MB, `PROCESS_SLOTS=1` is the safe choice.

The *System* and *Queue* pages show the memory of the bot **and** of everything it
started, which is what the server counts. `python -m telebatch check` compares the
machine's memory with `HEAVY_SLOTS`.

## Detected, not set

`check` and the start-up log also look at *where* TeleBatch runs (Termux, Windows,
Heroku, Render, a container; `utils/host.py`) and give hints for that place, for
example `MONGO_URI` and `TRUST_PROXY` on Heroku and Render. Nothing is changed by it.
