# Configuration

Settings come from environment variables; a `.env` file in the working folder is
read too (real variables win). All problems are reported together at start-up.
`python -m telebatch check` tests everything, including Telegram and MongoDB.

Tokens and keys that downloads need (a CDN token, an `Authorization` value) are not
settings: they are variables, saved while the bot runs and bound to their domains.
See [VARIABLES.md](VARIABLES.md).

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
| `BACKUP_HOURS` | `24` | 0 turns automatic backups off |
| `DB_CHECK_ON_START` | `true` | check the library file at every start (`PRAGMA quick_check`, a few seconds per GB) and repair it if it is damaged; the damaged file is kept beside it |
| `PLUGINS_DIR` | `plugins` | your own sources |

## Pipeline

| Name | Default | Meaning |
|---|---|---|
| `HEAVY_SLOTS` | 2 | videos and other big files at the same time |
| `LIGHT_SLOTS` | 4 | documents at the same time |
| `UPLOAD_SLOTS` | 3 | uploads at the same time |
| `READY_LIMIT` | 20 | downloaded files that may wait for an upload; above it downloads pause |
| `ATTEMPTS` | 2 | tries per file; permanent errors (404, private, …) are never retried |
| `JOB_TIMEOUT_MINUTES` | 180 | longest time for one download |
| `STALL_TIMEOUT_SECONDS` | 300 | give up when nothing moves for this long |
| `MAX_CRASHES` | 2 | a file that was running through more hard crashes is given up on |
| `MAX_FILE_MB` | 0 | size limit per file, 0 = none |
| `SPLIT_MB` | 1900 | files above this are split. Raise it (to 3900) only for a premium account |
| `MAX_BATCH_ITEMS` | 5000 | links per batch |
| `MAX_BATCH_FILE_MB` | 4 | size of a batch file |
| `AUTO_RESUME` | true | continue by itself after a restart; otherwise `/resume` |
| `ALLOW_PRIVATE_URLS` | false | allow links into private networks. Only if you trust every user |

## Dashboard

| Name | Default | Meaning |
|---|---|---|
| `ADMIN_PASSWORD` | – | at least 8 characters. Without it there is no dashboard, only `/health` |
| `ADMIN_USER` | `admin` | |
| `SECRET_KEY` | derived | signs the sessions. Changing it (or the password) signs everybody out |
| `HOST`, `PORT` | `0.0.0.0`, `8080` | |
| `PUBLIC_URL` | – | shown as a button in `/start` |
| `TRUST_PROXY` | false | `true` behind a proxy **you** control: the visitor's address and HTTPS are then taken from its headers |

## Other

| Name | Default | Meaning |
|---|---|---|
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `TIMEZONE` | `TZ`, else `UTC` | the zone of every time people read: log lines, the dashboard, bot messages, file names. A tz database name such as `Asia/Kolkata`, `Europe/Berlin`, `America/New_York`; abbreviations like `IST` are refused (ambiguous). Stored times stay UTC, so changing it changes no data |
| `UPDATE_YTDLP` | `true` | container only: update yt-dlp on every start |

## How many slots?

| Memory | `HEAVY_SLOTS` | `LIGHT_SLOTS` | `UPLOAD_SLOTS` |
|---|---|---|---|
| 512 MB | 1 | 4 | 2–3 |
| 1 GB | 2 | 6 | 3 |
| 2 GB and more | 3–4 | 8 | 4 |

The *System* and *Queue* pages show the memory of the bot **and** of everything it
started, which is what the server counts.
