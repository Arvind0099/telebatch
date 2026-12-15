<div align="center">

<img src="docs/images/banner.svg" width="100%" alt="TeleBatch: TXT downloader and uploader for Telegram. Send a .txt of links, get a tidy Telegram library.">

[![Tests](https://img.shields.io/github/actions/workflow/status/Arvind0099/telebatch/ci.yml?branch=main&style=for-the-badge&label=tests&logo=githubactions&logoColor=white)](https://github.com/Arvind0099/telebatch/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/docker-ready-2496ED?style=for-the-badge&logo=docker&logoColor=white)](docs/DEPLOY.md#docker-compose-on-any-vps)
[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-8B5CF6?style=for-the-badge)](LICENSE)
[![Stars](https://img.shields.io/github/stars/Arvind0099/telebatch?style=for-the-badge&logo=github&color=E3B341&label=stars)](https://github.com/Arvind0099/telebatch/stargazers)
[![Last commit](https://img.shields.io/github/last-commit/Arvind0099/telebatch?style=for-the-badge&logo=git&logoColor=white&color=0EA5E9&label=updated)](https://github.com/Arvind0099/telebatch/commits/main)

**Drop a file of links into Telegram. Get every file downloaded, uploaded and catalogued.**

<code>txt downloader</code> <code>txt uploader</code> <code>txt to video</code> <code>telegram uploader</code> <code>bulk downloader</code> <code>m3u8 / HLS</code> <code>yt-dlp</code> <code>self-hosted</code>

**[Features](#features)** · **[Screenshots](#screenshots)** · **[Quick start](#quick-start)** · **[Deploy](#deploy)** · **[Usage](#usage)** · **[API](#batch-api)** · **[FAQ](#faq-and-troubleshooting)** · **[Docs](#documentation)**

<br>

<img src="docs/images/queue.jpg" width="900" alt="The Queue page: overall progress, memory, free slots, the pipeline, time left and a running batch with live speeds">

<br><br>

<table>
<tr>
<td align="center" width="25%">📄<br><b>1 · Send a .txt</b><br><sub>One link per line, the title in front. Several batches in one file.</sub></td>
<td align="center" width="25%">🎞️<br><b>2 · Pick a quality</b><br><sub>The bot checks the file and shows what it found before anything starts.</sub></td>
<td align="center" width="25%">⚡<br><b>3 · It downloads</b><br><sub>Fair slots, live speed and time left, retries, restarts survived.</sub></td>
<td align="center" width="25%">📬<br><b>4 · It uploads</b><br><sub>Numbered and captioned in your channel, and kept in a searchable library.</sub></td>
</tr>
</table>

</div>

---

## Is it for you?

| A good fit | Not a fit |
|---|---|
| You have long lists of files you are allowed to download (lecture recordings, talks, course PDFs, public archives) and want them in a Telegram channel, numbered and searchable | Getting around DRM, paywalls or sign-ins you don't have. TeleBatch contains nothing for that |
| You want to send a file of 2,000 links and walk away: restarts, crashes and full disks included | A cluster of bots sharing one queue: run exactly one copy per bot token |
| You run it on a small VPS, a Windows PC, an old Android phone or a Heroku/Render container | A desktop download manager: it lives on a server and talks through Telegram and the browser |

## Features

<table>
<tr>
<td width="33%" valign="top">
<b>📦 Batches in, library out</b><br>
<code>.txt</code> / <code>.json</code> files or pasted links, several batches in one file, numbered per batch. Direct links, everything yt-dlp supports, and your own sources as plugins.
</td>
<td width="33%" valign="top">
<b>⚖️ Fair, frugal, no double work</b><br>
Users take turns; videos and documents have separate slots, so a PDF never waits behind a lecture. Files already in the library are skipped without a download slot.
</td>
<td width="33%" valign="top">
<b>🔁 Survives restarts</b><br>
The whole queue is saved and continues after a restart. The database is checked at start, damaged backups are salvaged, and an upload Telegram accepted is never lost.
</td>
</tr>
<tr>
<td valign="top">
<b>🎛️ Live settings</b><br>
Slots, limits, timeouts, retries, auto-resume, backups, log level, time zone: change them while the bot runs, from the dashboard or the owner's <code>/control</code> panel. No redeploy.
</td>
<td valign="top">
<b>🔑 Variables for tokens</b><br>
Write <code>{{CDN_TOKEN}}</code> in a link. It is filled in only for the domains you allowed, can be sent as an HTTP header, and is never shown or logged.
</td>
<td valign="top">
<b>▶️ YouTube from a server</b><br>
Upload a cookie jar and see whether YouTube still accepts it. When YouTube blocks the server's IP, those links wait and try again later instead of failing.
</td>
</tr>
<tr>
<td valign="top">
<b>📊 Progress you can trust</b><br>
Time left after about a minute, not after three files. A list of what remains per batch, colours per stage, one failure card per batch instead of a message per file.
</td>
<td valign="top">
<b>🔌 Batch API</b><br>
Other programs queue batches with an API key: <code>POST /api/v1/batches</code>, poll, cancel, get the Telegram links of the results.
</td>
<td valign="top">
<b>🛡️ Safe by default</b><br>
No default passwords, private networks blocked at every redirect, secrets masked everywhere, a brake on password guessing, a strict content security policy.
</td>
</tr>
</table>

<details>
<summary><b>Also inside</b></summary>
<br>

<table>
<tr><td width="50%">✂️ Big files split into playable parts</td><td width="50%">💾 Daily backups to Telegram (pinned) that a fresh server restores by itself</td></tr>
<tr><td width="50%">🎨 6 themes, light and dark, a phone layout, no CDN or build step</td><td width="50%">📈 Charts per stage and per failure kind</td></tr>
<tr><td width="50%">🔗 Share a page as a self-hosted link that expires</td><td width="50%">🕒 Every time shown in your time zone</td></tr>
<tr><td width="50%">🧩 Missing HLS pieces left out instead of failing the lecture</td><td width="50%">🖋️ Optional PDF watermark</td></tr>
<tr><td width="50%">🧪 A demo mode without Telegram</td><td width="50%">🔌 Your own sources as plugins</td></tr>
</table>
</details>

## Screenshots

<table>
<tr>
<td width="36%" rowspan="2" valign="top" align="center">
<img src="docs/images/telegram.jpg" alt="The bot in Telegram: a finished batch, a .txt file sent, the preview with the quality picker, and the live card of a running batch">
<br><sub><b>In Telegram.</b> Send a <code>.txt</code>: the bot previews it, asks for a quality and keeps one live card per batch.</sub>
</td>
<td width="64%" valign="top" align="center">
<img src="docs/images/batches.jpg" alt="Batches running on the Queue page: each file with its speed, size and time left">
<br><sub><b>Batches running.</b> Every file with its speed, size and time left; the rest waits its turn.</sub>
</td>
</tr>
<tr>
<td valign="top" align="center">
<img src="docs/images/newbatch.jpg" alt="The New batch dialog checking two batches as you type">
<br><sub><b>+ New batch.</b> Drop or paste a file: it is checked as you type, batch by batch.</sub>
</td>
</tr>
<tr>
<td colspan="2" align="center">
<img src="docs/images/library.jpg" width="49%" alt="The Library: every batch with its number of files">
<img src="docs/images/library-batch.jpg" width="49%" alt="One batch opened in the Library: its files, sizes and actions">
<br><sub><b>The library.</b> Every batch you ever ran; open one to search, rename, lock, export or share it.</sub>
</td>
</tr>
</table>

<details>
<summary>More: failed files, the phone layout, live settings</summary>
<br>
<table>
<tr>
<td width="72%" valign="top">
<img src="docs/images/failed.jpg" alt="The Failed page: failures per day, per kind and per step">
<img src="docs/images/settings.jpg" alt="Live settings, changed while the bot runs">
</td>
<td width="28%" valign="top" align="center">
<img src="docs/images/phone.jpg" alt="The Queue page on a phone">
</td>
</tr>
<tr>
<td align="center"><sub><b>Failed files</b> grouped by reason and step · <b>live settings</b>, no restart</sub></td>
<td align="center"><sub><b>On a phone</b></sub></td>
</tr>
</table>
</details>

## Quick start

No Telegram account, no configuration: the demo runs the whole pipeline and the dashboard, and files land in a folder instead of a channel.

```bash
git clone https://github.com/Arvind0099/telebatch && cd telebatch
pip install -r requirements.txt
python -m telebatch demo
```

> [!TIP]
> Open <http://localhost:8080>, sign in with `admin` / `demo`, click **+ New batch** and paste a few links.
> The files end up in `demo-data/storage`. The demo listens only on your own machine.

<details>
<summary>The same with Docker</summary>

```bash
docker build -t telebatch .
docker run --rm -p 127.0.0.1:8080:8080 -e HOST=0.0.0.0 telebatch python -m telebatch demo
```

`HOST=0.0.0.0` is needed inside the container; the port is still published to your machine only.
</details>

## Deploy

### 1. Collect five values

| Setting | Where from |
|---|---|
| `API_ID`, `API_HASH` | <https://my.telegram.org> → *API development tools* |
| `BOT_TOKEN` | [@BotFather](https://t.me/BotFather) → `/newbot` |
| `OWNER_ID` | your numeric Telegram id, e.g. from [@userinfobot](https://t.me/userinfobot) |
| `STORAGE_CHAT` | a channel you create, as `-100…`. Add the bot as **administrator** (post and pin messages) |

> [!IMPORTANT]
> The bot must be an **administrator** of the storage channel, allowed to post and pin messages. Otherwise it can't
> upload anything or keep its backups there.

Add `ADMIN_PASSWORD` (8 characters or more) if you want the dashboard; without it there is none.
Set `TIMEZONE` (for example `Asia/Kolkata` or `Europe/Berlin`) to read every time in your zone.

### 2. Pick a home

| Where | Cost | Keeps its data | MongoDB needed? | Effort | Guide |
|---|---|---|---|---|---|
| 🐳 **Docker on any VPS** (recommended) | a few dollars a month | ✅ a volume | no | easy | [Docker Compose](docs/DEPLOY.md#docker-compose-on-any-vps) |
| 🐧 **Linux VPS without Docker** | the same | ✅ | no | easy, one script | [systemd](docs/DEPLOY.md#linux-vps-without-docker) |
| 🪟 **Windows VPS (RDP) or PC** | your PC is free | ✅ | no | easy, one script | [Windows](docs/DEPLOY.md#windows-vps-over-remote-desktop-or-any-windows-pc) |
| 🟣 **Heroku** | Basic dyno | ❌ wiped daily | **yes** (free Atlas) | one button | [Heroku](docs/DEPLOY.md#heroku) |
| 🔷 **Render** | paid instance | only with a disk | yes, unless a disk | one button | [Render](docs/DEPLOY.md#render) |
| 📱 **Termux (Android)** | free, an old phone | ✅ | no | medium | [Termux](docs/DEPLOY.md#termux-android) |
| ▲ **Vercel** | – | – | – | **can't run it** | [why not](docs/DEPLOY.md#why-not-vercel) |

<p align="center">
<a href="https://heroku.com/deploy?template=https://github.com/Arvind0099/telebatch"><img src="docs/images/deploy-heroku.svg" alt="Deploy to Heroku" height="52"></a>
&nbsp;&nbsp;
<a href="https://render.com/deploy?repo=https://github.com/Arvind0099/telebatch"><img src="docs/images/deploy-render.svg" alt="Deploy to Render" height="52"></a>
</p>

<details open>
<summary><b>🐳 Docker on a VPS</b></summary>

```bash
git clone https://github.com/Arvind0099/telebatch && cd telebatch
cp .env.example .env              # fill in the five values (+ ADMIN_PASSWORD)
docker compose up -d --build
docker compose logs -f
docker compose exec bot python -m telebatch check
```

Data lives in the `data` volume. Update with `git pull && docker compose up -d --build`: running batches are saved on
stop and continue afterwards. HTTPS with Caddy, MongoDB on the same server: [docs/DEPLOY.md](docs/DEPLOY.md#https-with-caddy).
</details>

<details>
<summary><b>🐧 Linux VPS without Docker (Ubuntu / Debian)</b></summary>

```bash
sudo apt-get install -y git
sudo git clone https://github.com/Arvind0099/telebatch /opt/telebatch
sudo /opt/telebatch/deploy/linux/install.sh     # Python, ffmpeg, deno, a venv and a systemd service
sudo nano /opt/telebatch/.env                   # the five values, ADMIN_PASSWORD
sudo systemctl start telebatch
journalctl -u telebatch -f
```

Run the script again at any time; `deploy/linux/update.sh` updates the code and the packages.
</details>

<details>
<summary><b>🪟 Windows VPS over Remote Desktop, or any Windows PC</b></summary>

In PowerShell:

```powershell
git clone https://github.com/Arvind0099/telebatch C:\telebatch; cd C:\telebatch
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1   # finds or installs Python and ffmpeg
notepad .env                                                          # the five values
powershell -ExecutionPolicy Bypass -File deploy\windows\start.ps1
```

`deploy\windows\autostart.ps1` keeps it running after you close Remote Desktop and starts it with Windows.
The dashboard is at `http://localhost:8080` inside the RDP session. Details and how to reach it from other computers:
[docs/DEPLOY.md](docs/DEPLOY.md#windows-vps-over-remote-desktop-or-any-windows-pc).
</details>

<details>
<summary><b>🟣 Heroku</b></summary>

Click the button above, or:

```bash
heroku create my-telebatch --stack container
heroku config:set API_ID=… API_HASH=… BOT_TOKEN=… OWNER_ID=… STORAGE_CHAT=… \
  MONGO_URI=… ADMIN_PASSWORD=… TRUST_PROXY=true HEAVY_SLOTS=1 TIMEZONE=Asia/Kolkata
git push heroku main
heroku ps:type web=basic
```

> ⚠️ **Heroku wipes the disk at every restart** (at least once a day), so set `MONGO_URI`: without it the library comes
> back from the Telegram backup, but an unfinished queue is lost.

`/stats` and the Queue page count down to the next automatic restart.
</details>

<details>
<summary><b>🔷 Render</b></summary>

Click the button above, or in the Render dashboard: *New → Blueprint →* your repository. [`render.yaml`](render.yaml)
asks for the secrets and makes a random `SECRET_KEY`. Use a paid instance (a free one sleeps after 15 minutes and then
doesn't answer in Telegram) and either a disk or `MONGO_URI`.
</details>

<details>
<summary><b>📱 Termux (Android)</b></summary>

Install Termux from F-Droid or its GitHub releases, then:

```bash
pkg upgrade && pkg install git
git clone https://github.com/Arvind0099/telebatch ~/telebatch
bash ~/telebatch/deploy/termux/install.sh       # Python, ffmpeg, node, the packages (a few minutes, once)
nano ~/telebatch/.env
```

Keep the phone on a charger and stop Android from killing Termux: [docs/DEPLOY.md](docs/DEPLOY.md#termux-android).
</details>

<details>
<summary><b>▲ Why not Vercel?</b></summary>

Vercel runs short functions: a request comes in, a function answers and ends after a few minutes at most. TeleBatch
holds one connection to Telegram for as long as it runs, downloads for hours with yt-dlp and ffmpeg, and needs a disk
that is still there tomorrow. Use a platform that runs a container all the time (Render, Heroku, Railway, Koyeb,
Fly.io) or a small VPS. [More](docs/DEPLOY.md#why-not-vercel).
</details>

### 3. Say hello

Send your bot `/start`, then a batch file (below). Nobody else can use the bot until you add them with `/allow <id>`.
`python -m telebatch check` tests everything: Python, ffmpeg, yt-dlp and its JS runtime, the data folder, MongoDB,
the Telegram login, the storage chat and the time zone.

## Usage

### Batch files

The simplest batch is one link per line. The text before the link is the title; without one, the title comes from the link.

```text
# Physics, unit 3          (lines starting with # are skipped)
Lecture 1: https://example.com/videos/lecture-1.mp4
Lecture 2: https://www.youtube.com/watch?v=VIDEO_ID
https://example.com/notes/unit-3.pdf
```

Send it as a `.txt` file (the caption or file name becomes the batch name) or simply paste the links into the chat.
The bot answers with a preview and a quality picker; **Start** queues it.

**Several batches in one file.** A `[[Name]]` header on its own line starts a batch; a header in front of a link applies to that line only.

```text
[[Physics]]
Lecture 1: https://example.com/phy/1.mp4
Welcome: https://example.com/shared/welcome.mp4
[[Chemistry]]
Lecture 1: https://example.com/chem/1.mp4
Welcome: https://example.com/shared/welcome.mp4
[[Maths]] Formula sheet: https://example.com/maths/formulas.pdf
```

* Each batch is numbered from 1. Lines before the first header go to the default batch (caption or file name).
* The same file in two batches (`welcome.mp4` above) is downloaded **once** and added to both.
* The same link twice in one batch is kept once. Batch names ignore case: `[[physics]]` is `[[Physics]]`.
* Lines that can't be used come back with their line numbers; a long list arrives as a `.txt` file.

<details>
<summary>The same in JSON</summary>

```json
{
  "Physics": {
    "Lecture 1": "https://example.com/phy/1.mp4",
    "Welcome": { "url": "https://example.com/shared/welcome.mp4" }
  },
  "Chemistry": {
    "Lecture 1": "https://example.com/chem/1.mp4",
    "Welcome": "https://example.com/shared/welcome.mp4"
  },
  "Loose notes": "https://example.com/notes.pdf"
}
```

A list works too: `["https://…", {"title": "Lecture 1", "url": "https://…", "batch": "Physics"}]`.
Every rule: [docs/BATCH_FILES.md](docs/BATCH_FILES.md).
</details>

On the dashboard, **+ New batch** takes a dropped, chosen or pasted file and checks it live before you start:
how many files, how many unique, each batch with its count, repeats, and every skipped line with the reason.

**While it runs**, one card per batch stays up to date in Telegram: speed, size and stage of every file, and the time
left. Failures collect on one failure card per batch, and the end of the batch brings the list of what failed as a
`.txt` file; `/retry` queues them again.

### Tokens in links: variables

Some links need a token or a header. Save it once as a variable (the value goes on the second line), then write
`{{NAME}}` in your links.

```text
/var CDN_TOKEN cdn.example.com
the-secret-token-value
```

```text
Lecture 1: https://cdn.example.com/v/1.mp4?token={{CDN_TOKEN}}
```

* A variable is filled in **only** for its domains (and their subdomains), at download time. The stored link keeps `{{CDN_TOKEN}}`.
* Add a header name (`/var SITE_AUTH files.example.com Authorization`) and the value is also sent as that header with every download from those domains.
* Your own variables (`/var`) override the shared ones the owner sets with `/sharedvar` or on the dashboard.
* Values can be set but never read back. The message with the value is deleted at once; logs, failures and the dashboard show `<CDN_TOKEN>` instead.

More: [docs/VARIABLES.md](docs/VARIABLES.md).

### YouTube

From a datacenter IP, YouTube often asks for a sign-in. TeleBatch has three answers:

1. **Cookies.** Export `cookies.txt` (Netscape format) from a browser signed in to YouTube, ideally a spare account. Reply to it with `/cookies` or drop it on the dashboard's **Cookies** card. The bot shows how many login cookies the jar holds, when they expire, and whether YouTube has **rejected** them since.
2. **A JavaScript runtime.** YouTube's player needs one (deno, or node 22+); without it only some formats, or none, are offered. The Docker image and the install scripts bring it; `python -m telebatch check` says whether it is there.
3. **Patience when the IP is blocked.** If YouTube refuses the server itself, the bot tries other player clients once; then YouTube links wait and try again after `BLOCK_WAIT_MINUTES` while the rest of the batch goes on. They don't count as failed, and you get one message, not one per video.

More: [docs/YOUTUBE.md](docs/YOUTUBE.md).

### Commands

| Who | Commands |
|---|---|
| Everybody you allowed | `/status` `/cancel` `/retry` `/files` `/search` `/settings` `/caption` `/thumb` `/stop` `/vars` `/var` `/help` `/ping` |
| Sudo users (`SUDO_IDS`) | `/stats` `/users` `/allow` `/deny` `/resume` |
| Owner (`OWNER_ID`) | `/control` `/sharedvar` `/cookies` `/watermark` `/defthumb` `/backup` `/restore` `/log` `/restart` |

<details>
<summary>What each command does</summary>

| Command | |
|---|---|
| `/status` | What is running, with memory, disk and uptime |
| `/cancel [n]` | Stop your batches, or file number *n* |
| `/retry` | Queue your failed files again |
| `/files [name]` · `/search words` | Browse the library by batch, or find files by title |
| `/settings` · `/caption` · `/thumb` | Your quality, caption line and thumbnail |
| `/stop` | Stop sending you files from the library |
| `/vars` · `/var` | List your variables and the shared ones; save, show or remove your own |
| `/stats` | Server, library and sync, and on Heroku the next automatic restart |
| `/users` · `/allow id` · `/deny id` | Who has access; `/deny` also stops that person's batches |
| `/resume` | Continue work an earlier run of the bot left behind (when auto-resume is off) |
| `/control` | The live settings panel; `/control heavy_slots 1` or `/control heavy_slots default` also work |
| `/sharedvar` | Variables every user's batches may use |
| `/cookies` | Cookie jar status; reply to a `cookies.txt` to replace it, `/cookies clear` to remove it |
| `/watermark` | The PDF watermark: on/off, text and style |
| `/defthumb` | The default thumbnail of everybody's videos or documents |
| `/backup` · `/restore` | Back up now; merge a backup you reply to (only adds, damaged backups are salvaged) |
| `/log` · `/restart` | The log file (masked); restart, running batches continue afterwards |
</details>

### The dashboard

| Page | What you do there |
|---|---|
| **Queue** | Watch every batch live; **+ New batch**; time left; the *Remaining* list per batch; charts; the next Heroku restart |
| **Library** | Browse, search, rename, lock and export batches; send files to Telegram |
| **Failed** | Every failure with its reason, grouped by kind; failures per day; retry |
| **History** | How every file ended |
| **Logs** | The live log, secrets masked |
| **System** | Health, sync and backups, cookies, variables, API keys, default thumbnails, shared links |
| **Settings** | Live settings and the PDF watermark |

Most pages have **Share**: the page becomes a self-hosted link that expires after 1 hour, 24 hours or 7 days, with
secrets masked. Revoke it any time on System. Queue, Failed and History have **Clear…**, for everybody or one user.
On phones the tabs move into a side panel.

### Live settings

Most limits can be changed while the bot runs: on the dashboard's **Settings** page or with the owner's `/control`
panel. A change applies at once (more slots start more files immediately; fewer slots never interrupt a running file),
is saved in the database and survives restarts. The environment variable is only the default, and **Back to default**
returns to it.

| Group | Settings |
|---|---|
| Speed | heavy, light and upload slots · finished files waiting · pieces per video at once |
| Reliability | tries per file · time limit per file · stuck timeout · crashes a file may cause · auto-resume · missing HLS pieces allowed |
| Limits | largest download · split uploads above · links per batch · batch file size |
| Maintenance | backup interval · log detail · time zone |
| YouTube · Sharing · API | wait when YouTube refuses the server · player clients · shared link lifetime and size · API rate and open files |
| PDF watermark | on/off · text · style · colour · strength · size |

Credentials, ids, chats, paths, MongoDB and the dashboard's own secrets stay in the environment only.
Every setting, its default and range: [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

<details>
<summary>How many slots for my server?</summary>

| Memory | `HEAVY_SLOTS` | `LIGHT_SLOTS` | `UPLOAD_SLOTS` |
|---|---|---|---|
| 512 MB | 1 | 4 | 2–3 |
| 1 GB | 2 | 6 | 3 |
| 2 GB and more | 3–4 | 8 | 4 |

The Queue and System pages show the memory of the bot **and** of everything it started, which is what the server counts.
</details>

### PDF watermark

Optional: put a line of text on every page of the PDFs the bot downloads, without re-rendering the page.
Install it with `pip install -r requirements-pdf.txt` (the Docker image has it), then switch it on with `/watermark`
or on the Settings page. If marking a PDF goes wrong for any reason, the original file is uploaded.

### Batch API

Let a script, a scraper or another bot queue batches. On the dashboard, **System → API access → + New key**: name it
and choose which user it acts as. The key is shown **once**; only its SHA-256 is stored.

```bash
KEY=tbk_…   # from the dashboard
curl -sS https://bot.example.com/api/v1/batches \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: physics-unit-3" \
  -d '{"name": "Physics, unit 3",
       "links": ["Lecture 1: https://example.com/l1.mp4",
                 {"title": "Notes", "url": "https://example.com/notes.pdf"}]}'

curl -sS https://bot.example.com/api/v1/batches/BATCH_ID -H "Authorization: Bearer $KEY"          # state, counts, eta_seconds
curl -sS https://bot.example.com/api/v1/batches/BATCH_ID/files -H "Authorization: Bearer $KEY"    # Telegram links
curl -sS -X DELETE https://bot.example.com/api/v1/batches/BATCH_ID -H "Authorization: Bearer $KEY" # cancel
```

* `X-API-Key: tbk_…` works as well. A key in the address is refused, so it never ends up in a proxy log.
* API batches are ordinary batches: fair share, a status card in the acting user's chat, cancellable from Telegram, restart-safe.
* Each key has a rate limit. Browsers can call it only from origins you list in `API_CORS_ORIGINS`.

All endpoints, status codes and the dashboard's own API: [docs/API.md](docs/API.md).

### Your own sources

A source turns a link into a file on disk. Copy `plugins/_example.py` to `plugins/mysite.py`, change it, restart:

```python
class MySite(Source):
    name = "mysite"

    def score(self, url):            # 0 = not mine, 90+ = made for this site
        return 90 if urlsplit(url).hostname == "files.example.com" else 0

    async def fetch(self, ctx):      # write into ctx.work_dir, report progress, return Fetched(path)
        ...
```

Timeouts, cancelling, retries, progress cards and the private-network guard are taken care of.
Recipe: [docs/ADDING_A_SOURCE.md](docs/ADDING_A_SOURCE.md).

## How it works

```mermaid
flowchart LR
  IN["Batch file, links<br/>or API call"] --> P["Parse<br/>number, dedupe"]
  P --> Q[("Saved queue")]
  Q --> K{"Already in<br/>the library?"}
  K -- yes --> KN["Added to the batch,<br/>no download"]
  K -- no --> F["Fair line<br/>per user and lane"]
  F --> D["Download<br/>direct, yt-dlp, plugins"]
  D --> X["Post-process<br/>(optional)"]
  X --> U["Upload to Telegram<br/>split if big"]
  U --> LIB[("Library<br/>SQLite")]
  LIB -. outbox .-> M[("MongoDB<br/>optional")]
  LIB -. daily, verified .-> T["Telegram backup<br/>pinned"]
```

* **One event loop, never blocked.** Database work runs on database threads, files on worker threads, yt-dlp and ffmpeg as child processes.
* **No polling.** The dispatcher wakes up when something changes.
* **Every file ends exactly once**, through one function, so the numbers always add up.
* **SQLite first.** Every write lands in SQLite at once; MongoDB follows in the background and catches up after an outage.
* **Nothing gets lost.** The library file is checked at start and a damaged one is repaired by copying out every readable row. Restored backups are checked the same way, and backups are verified before they are uploaded and pinned. If the database can't record an upload Telegram already accepted, a rescue journal keeps it until the next start.
* **Partial videos instead of failures.** When the server of a streamed (HLS) video has lost a few pieces, TeleBatch leaves them out: you get the lecture minus a few seconds, and the report says what was missing.

Deeper: [Architecture](docs/ARCHITECTURE.md) · [Database](docs/DATABASE.md).

<details>
<summary><b>Which storage do I need?</b></summary>

| You run it on | Use | What survives a restart |
|---|---|---|
| VPS, Windows, Termux or Docker with a volume | nothing else | everything |
| Heroku or Render without a disk | + `MONGO_URI` | everything |
| Heroku without MongoDB | Telegram backups only | the library up to the last backup; **not** the queue, variables, cookies or API keys |

Cookies and variables are kept under secret keys: never in a log or a Telegram backup, but in your MongoDB if you use one.
</details>

## FAQ and troubleshooting

| Problem | Try |
|---|---|
| *The bot can't open the chat -100…* | Add the bot to that channel as an administrator |
| YouTube: *sign in to confirm you're not a bot* | Owner: reply to a `cookies.txt` with `/cookies`, or upload it on System |
| The Cookies card says *rejected* | The account signed out or the cookies rotated: export them again |
| YouTube links are *waiting* | YouTube refuses the server's IP. They try again by themselves; on Heroku a restart usually brings a new IP |
| YouTube offers few or no formats | The JS runtime is missing: `python -m telebatch check` |
| A site that used to work fails | Update yt-dlp: restart the container (it updates at every start), or `pip install -U yt-dlp` |
| Videos without sound, length or thumbnail | Install ffmpeg (`python -m telebatch check`) |
| *variable X is not set* / *may not be sent to …* | Add it with `/var`, or add the link's domain to the variable |
| *links to private networks are not allowed* | Intended. For a server in your own network set `ALLOW_PRIVATE_URLS=true` |
| Out of memory on 512 MB | `/control heavy_slots 1`, `/control upload_slots 2`: no restart needed |
| Times are off by hours | Set `TIMEZONE` to a name like `Europe/Berlin`; abbreviations like `IST` are refused as ambiguous |

<details>
<summary><b>Can I run two copies for more speed?</b></summary>

No. Run exactly one copy per bot token and database: the scheduler keeps its state in memory, and two bots with one
token disturb each other. Raise the slots instead, if the memory allows.
</details>

<details>
<summary><b>What happens to a running batch when the server restarts?</b></summary>

It is saved before the bot stops and continues after the start. Nothing is counted as failed. A file that was running
when the process was killed hard gets a few chances before it is given up on.
</details>

<details>
<summary><b>How do I move to another server?</b></summary>

`/backup` on the old one, stop it, start the new one with the same settings and an empty data folder: it restores the
pinned backup by itself and, with MongoDB, fetches what is newer. Details in [docs/DEPLOY.md](docs/DEPLOY.md#moving-to-another-server).
</details>

<details>
<summary><b>Does it download DRM-protected or paid content?</b></summary>

No. TeleBatch contains nothing to get around DRM, paywalls or access controls, and contributions that do are not accepted.
</details>

## Editing it with an AI assistant

The repository is set up so an AI coding assistant finds its way without reading everything:

* [`AGENTS.md`](AGENTS.md) holds the commands, a table of which files to open for which change, and the rules that keep it working. Codex, Cursor, Copilot and most other assistants read it on their own; `CLAUDE.md`, `.github/copilot-instructions.md` and `.cursor/rules/` are short pointers to it.
* [`docs/CODEMAP.md`](docs/CODEMAP.md) has one line per source file, so the assistant opens two files instead of twenty. `python scripts/codemap.py` rebuilds it, and a test fails when it is out of date.
* `.cursorignore` and `.aiderignore` keep images, databases and logs out of the assistant's context.
* Start a session with the task and *"read AGENTS.md first"*; ask for `python -m pytest` and `ruff check .` at the end.

## Documentation

| | |
|---|---|
| [Deploying](docs/DEPLOY.md) | Docker, Linux, Windows, Heroku, Render, Termux, HTTPS, moving servers |
| [Configuration](docs/CONFIGURATION.md) | every setting, its default and range |
| [Batch files](docs/BATCH_FILES.md) | every rule of the TXT and JSON formats |
| [Variables](docs/VARIABLES.md) | tokens and headers in links |
| [YouTube](docs/YOUTUBE.md) | cookies, the JS runtime, blocked server IPs |
| [API](docs/API.md) | the batch API and the dashboard's own API |
| [Adding a source](docs/ADDING_A_SOURCE.md) | a plugin for your own site |
| [Architecture](docs/ARCHITECTURE.md) | the life of a file, the rules worth keeping |
| [Database](docs/DATABASE.md) | SQLite, MongoDB sync, backups, schema changes |
| [Code map](docs/CODEMAP.md) | one line per source file |

## Contributing

```bash
pip install -r requirements-dev.txt
python -m pytest        # no internet, no Telegram account
ruff check .
```

Read [CONTRIBUTING.md](CONTRIBUTING.md) first, and be kind: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

<p align="center">
<a href="https://github.com/Arvind0099/telebatch/issues/new?template=bug_report.yml"><b>🐛 Report a bug</b></a> &nbsp;·&nbsp;
<a href="https://github.com/Arvind0099/telebatch/issues/new?template=feature_request.yml"><b>💡 Suggest a feature</b></a> &nbsp;·&nbsp;
<a href="https://github.com/Arvind0099/telebatch/security/advisories/new"><b>🔒 Report a security problem</b></a> (privately, see <a href="SECURITY.md">SECURITY.md</a>)
</p>

## Use it responsibly

> [!CAUTION]
> Download only what you are allowed to download and store. You are responsible for what your bot fetches and for
> who you `/allow`. Plugins run inside the bot with all its rights: only install code you trust.

## Credits

<div align="center">

Made with ❤️ by **[Arvind0099](https://github.com/Arvind0099)**

<sub>Built on the shoulders of
<a href="https://github.com/yt-dlp/yt-dlp">yt-dlp</a> ·
<a href="https://github.com/TelegramPlayGround/PyroTGFork">Pyrogram (pyrotgfork)</a> ·
<a href="https://github.com/aio-libs/aiohttp">aiohttp</a> ·
<a href="https://ffmpeg.org">FFmpeg</a> ·
<a href="https://github.com/giampaolo/psutil">psutil</a> ·
<a href="https://github.com/mongodb/mongo-python-driver">PyMongo</a></sub>

<br>

If TeleBatch saves you time, a ⭐ on the repo helps other people find it.

</div>

## License

TeleBatch is free software: you can redistribute it and/or modify it under the terms of the
**[GNU General Public License v3.0](LICENSE)**, or (at your option) any later version.

Copyright © 2026 [Arvind0099](https://github.com/Arvind0099)

In short: you may use, change and share it, even commercially. If you share a changed version, it must stay under
the GPL with its source code available, keep the copyright notices, and say what you changed. It comes with no
warranty. The [LICENSE](LICENSE) file is the binding text.
