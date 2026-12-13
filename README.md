# TeleBatch

**Send a Telegram bot a list of links. It downloads every file, stores it in your
channel, and keeps a searchable library.**

Python 3.11+ · fully async · SQLite with optional MongoDB · live dashboard · made
for small servers (512 MB)

![Dashboard](docs/images/queue.jpg)

<!-- Replace YOUR_NAME/YOUR_REPO after you push:
[![Deploy](https://www.herokucdn.com/deploy/button.svg)](https://heroku.com/deploy?template=https://github.com/YOUR_NAME/YOUR_REPO)
-->

## What you get

| | |
|---|---|
| **Batches** | `.txt` / `.json` files or pasted links, up to thousands of files each |
| **Sources** | Direct file links (resumable) and everything yt-dlp supports. Your own site is [one small class](docs/ADDING_A_SOURCE.md) |
| **No double work** | Files already in the library are skipped at once, without a download slot |
| **Fair** | Users take turns; videos and documents have separate slots, so a PDF never waits for a lecture |
| **Survives restarts** | The whole queue is saved. A restart records nothing as failed and continues where it stopped |
| **Big files** | Split automatically (videos into playable parts) |
| **Library** | Browse, search, send, rename, lock, export; in Telegram and in the browser |
| **Dashboard** | Live queue, library, failures with reasons, history, logs, system, 6 themes, light and dark, phone-friendly. No CDN, no build step |
| **Backups** | The library is backed up to Telegram every day; a fresh server restores itself |
| **Safe by default** | No default passwords, secrets masked in logs, private networks blocked, brute-force brake |

## Try it in one minute, without Telegram

```bash
git clone https://github.com/YOUR_NAME/YOUR_REPO telebatch && cd telebatch
pip install -r requirements.txt
python -m telebatch demo
```

Open <http://localhost:8080> and sign in with `admin` / `demo`. Add a few links;
files land in `demo-data/storage` instead of Telegram. (The demo only listens on
your own machine.)

## Run it for real

**1. Collect five values**

| Setting | Where from |
|---|---|
| `API_ID`, `API_HASH` | <https://my.telegram.org> → *API development tools* |
| `BOT_TOKEN` | [@BotFather](https://t.me/BotFather) → `/newbot` |
| `OWNER_ID` | your numeric id, e.g. from [@userinfobot](https://t.me/userinfobot) |
| `STORAGE_CHAT` | a channel you create, as `-100…`. Add the bot as **administrator** (post and pin messages) |

**2. Put them into `.env`**

```bash
cp .env.example .env
```

Set `ADMIN_PASSWORD` too if you want the dashboard.

**3. Start**

```bash
docker compose up -d --build          # recommended
# or, without Docker (needs Python 3.11+ and ffmpeg):
python -m telebatch check             # tells you what is missing
python -m telebatch
```

Then send your bot `/start` and a file like this:

```text
# Physics, unit 3
Lecture 1: https://example.com/videos/lecture-1.mp4
Lecture 2: https://www.youtube.com/watch?v=dQw4w9WgXcQ
Notes: https://example.com/notes/unit-3.pdf
```

Heroku, a plain VPS, HTTPS and updates: [docs/DEPLOY.md](docs/DEPLOY.md).

## Commands

| Who | Commands |
|---|---|
| Everybody with access | `/status` `/cancel` `/retry` `/files` `/search` `/stop` `/settings` `/caption` `/thumb` `/help` `/ping` |
| Sudo users | `/stats` `/users` `/allow` `/deny` `/resume` |
| Owner | `/cookies` `/backup` `/restore` `/log` `/restart` |

Nobody can use the bot until you add them with `/allow <id>`.

## How it works

```mermaid
flowchart LR
  A[batch file or links] --> B[parse] --> C[(saved queue)]
  C --> D{in the<br>library?}
  D -- yes --> Z[known, done]
  D -- no --> E[fair queue<br>per user and lane]
  E --> F[download<br>source plugin] --> G[ready<br>bounded] --> H[upload<br>Telegram] --> I[(library)]
  I -. outbox .-> M[(MongoDB)]
  I -. daily .-> T[Telegram backup]
```

* One event loop. Nothing blocks it: database work runs on database threads,
  files on worker threads, yt-dlp and ffmpeg as child processes.
* No polling: the dispatcher wakes up when something changes.
* A job can end only once and only through one function, so the numbers always
  add up.
* Every write goes to SQLite at once. MongoDB, if you use it, follows in the
  background; if it is down the bot doesn't notice and catches up later.

More: [Architecture](docs/ARCHITECTURE.md) · [Database](docs/DATABASE.md) ·
[Configuration](docs/CONFIGURATION.md) · [Dashboard API](docs/API.md) ·
[Adding a source](docs/ADDING_A_SOURCE.md) · [Contributing](CONTRIBUTING.md)

## Which storage do I need?

| You run it on | Use | What survives a restart |
|---|---|---|
| VPS / Docker with a volume | nothing else | everything |
| Heroku or similar (disk is wiped) | + `MONGO_URI` | everything |
| Heroku without MongoDB | Telegram backups only | the library up to the last backup, **not** the queue |

## Troubleshooting

| Problem | Try |
|---|---|
| *The bot can't open the chat -100…* | Add the bot to that channel as an administrator |
| YouTube: *the site wants a sign-in* | Owner: reply to a Netscape `cookies.txt` with `/cookies` |
| A site that used to work fails | Restart: the container updates yt-dlp on every start |
| Videos without sound, length or thumbnail | Install ffmpeg (`python -m telebatch check`) |
| *links to private networks are not allowed* | Intended. For a server in your own network set `ALLOW_PRIVATE_URLS=true` |
| Out of memory on 512 MB | `HEAVY_SLOTS=1`, `UPLOAD_SLOTS=2` |

## Use it responsibly

Download only what you are allowed to download. TeleBatch contains nothing to get
around DRM or access controls, and contributions that do are not accepted.

## License

[MIT](LICENSE)
