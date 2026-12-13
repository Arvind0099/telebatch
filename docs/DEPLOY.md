# Deploying

TeleBatch is one long-running Python process. Wherever it runs, it needs:

* a process that **keeps running**: it holds a connection to Telegram and waits
  for your messages;
* **ffmpeg** (joining video and sound, thumbnails, splitting big files);
* a **writable disk** for the database and the files it is working on, or
  `MONGO_URI` where the disk doesn't last (the queue and the library then live in
  MongoDB too);
* about **512 MB of memory** with `HEAVY_SLOTS=1`; more for more videos at once
  ([how many slots?](CONFIGURATION.md#how-many-slots));
* for YouTube, a **JavaScript runtime** (deno, or node 22 or newer):
  [below](#javascript-for-youtube).

Run exactly **one copy per bot token and database**: the scheduler keeps its state in
memory, and a second copy would work on the same queue. On Heroku keep *preboot*
off, and on Render deploy while nothing runs ([below](#render)).

## Which one?

Prices change: check the current ones before you choose.

| Where | Cost | Keeps its data | Sleeps? | MongoDB needed? | Dashboard at | Effort |
|---|---|---|---|---|---|---|
| [Docker on a VPS](#docker-compose-on-any-vps) | a small VPS, a few dollars a month | yes (a volume) | no | no | `https://your.domain` with Caddy | easy |
| [Linux VPS without Docker](#linux-vps-without-docker) | the same | yes | no | no | `https://your.domain`, or an SSH tunnel | easy |
| [Windows VPS or PC](#windows-vps-over-remote-desktop-or-any-windows-pc) | a Windows VPS costs more than Linux; your own PC is free | yes | no (a PC: if Windows sleeps) | no | `http://localhost:8080` in the Remote Desktop session | easy |
| [Heroku](#heroku) | Basic dyno $7 a month; Eco $5 for 1,000 hours | **no**: wiped at least once a day | Eco: after 30 min without a visit. Basic: no | **yes** (a free Atlas cluster) | `https://<app>-<id>.herokuapp.com` | easy |
| [Render](#render) | paid instance (0.5 CPU, 512 MB); free tier for trying | only with a paid disk | free: after 15 min without a visit. Paid: no | **yes**, unless a disk | `https://<name>.onrender.com` | easy |
| [Termux (Android)](#termux-android) | free, your phone | yes | Android stops it unless you prevent that | no | `http://127.0.0.1:8080` on the phone | medium |
| [Vercel](#why-not-vercel) | – | – | – | – | – | **can't run it** |

"Sleeps" matters more than it seems: a sleeping bot doesn't answer in Telegram.
Only a visit to the dashboard wakes it, because Telegram messages don't reach the
server as web traffic.

Whatever you choose, first collect the five values from the README (`API_ID`,
`API_HASH`, `BOT_TOKEN`, `OWNER_ID`, `STORAGE_CHAT`), and afterwards let
`python -m telebatch check` test everything: settings, ffmpeg, the JavaScript
runtime, the data folder, MongoDB, Telegram, and hints for the place it runs.

## Docker Compose on any VPS

The recommended way: the image brings Python, ffmpeg and everything else, and
fetches the newest yt-dlp at every start. Any Linux VPS with 1 GB of memory is
plenty (512 MB works with `HEAVY_SLOTS=1`).

1. Install Docker Engine with the compose plugin:
   <https://docs.docker.com/engine/install/>.
2. Get TeleBatch and fill in the settings:

   ```bash
   git clone https://github.com/Arvind0099/telebatch telebatch && cd telebatch
   cp .env.example .env
   nano .env
   ```

3. Start it, follow the log, test the settings:

   ```bash
   docker compose up -d --build
   docker compose logs -f
   docker compose exec bot python -m telebatch check
   ```

The data lives in the `data` volume and survives rebuilds. Running batches are
saved on stop (compose gives it 40 seconds) and continue afterwards.

**Update:** `git pull && docker compose up -d --build`. yt-dlp updates itself at
every start (`UPDATE_YTDLP=true`).

**MongoDB on the same server** (optional): `MONGO_URI=mongodb://mongo:27017` in
`.env`, then `docker compose --profile mongo up -d --build`.

### HTTPS with Caddy

The dashboard listens on `127.0.0.1` only, so nobody reaches it over plain HTTP.
The compose file has a ready Caddy service that gets a certificate by itself:

1. Point your domain (an `A` record) at the server, and open ports 80 and 443
   (`sudo ufw allow 80,443/tcp` with ufw; in your provider's firewall too).
2. In `.env`:

   ```ini
   DOMAIN=bot.example.com
   TRUST_PROXY=true
   PUBLIC_URL=https://bot.example.com
   ```

3. `docker compose --profile https up -d --build` (add `--profile mongo` if you use
   it). The dashboard is at `https://bot.example.com`.

The Caddyfile is [deploy/caddy/Caddyfile](../deploy/caddy/Caddyfile). Without a
domain, use an SSH tunnel instead:
`ssh -L 8080:127.0.0.1:8080 you@server`, then open <http://localhost:8080>.

## Linux VPS without Docker

[deploy/linux/install.sh](../deploy/linux/install.sh) sets everything up on Ubuntu or
Debian as a systemd service, and does it again safely whenever you run it:

```bash
sudo apt-get install -y git
sudo git clone https://github.com/Arvind0099/telebatch /opt/telebatch
sudo /opt/telebatch/deploy/linux/install.sh
sudo nano /opt/telebatch/.env          # the five values, ADMIN_PASSWORD
sudo systemctl start telebatch
journalctl -u telebatch -f
```

What it does, step by step:

1. Installs Python 3.11 or newer, `python3-venv`, ffmpeg, git, curl and unzip with
   apt. Ubuntu 22.04 has Python 3.10, so the script takes its `python3.11` package;
   with no Python 3.11 at all (Debian 11) it stops and points here: use Docker.
2. Creates the system account `telebatch` (no login, no home folder of its own).
3. Makes a virtual environment in `/opt/telebatch/.venv` and installs
   `requirements.txt`. root owns the program; the service can only read it.
4. Installs **deno** with deno's official installer
   (<https://docs.deno.com/runtime/getting_started/installation/>): it downloads
   one release zip from `dl.deno.land` and puts the single `deno` program into
   `/usr/local/bin`. The script runs it with `CI=true`, which skips the installer's
   optional step that edits your shell profile. `--no-deno` skips this; node 22 or
   newer works too ([below](#javascript-for-youtube)).
5. Copies `.env.example` to `.env` the first time, adds `HOST=127.0.0.1` (the
   dashboard only on this machine), and lets root own it with the service
   allowed to read it (`640`).
6. Creates `/opt/telebatch/data`, owned by the service account.
7. Installs [deploy/telebatch.service](../deploy/telebatch.service) with your folder
   and account filled in, enables it, and starts it once `.env` is filled in. The
   service may write only to `data` and its cache folder (`/var/cache/telebatch`).

Clone it to `/opt` (or another folder outside `/home`): the service account
can't read home folders. Another account name: `TELEBATCH_USER=name` before the
command. `--help` lists the options.

**Update:** `sudo /opt/telebatch/deploy/linux/update.sh` pulls the new code, runs
`install.sh --upgrade` (newer packages and deno) and restarts; the queue continues.
Sites change often, so update yt-dlp alone every week from root's crontab
(`sudo crontab -e`):

```cron
0 5 * * 1  /opt/telebatch/deploy/linux/update.sh --yt-dlp >/dev/null
```

**Test the settings:** `cd /opt/telebatch && sudo -u telebatch .venv/bin/python -m telebatch check`.

### HTTPS without Docker

Install Caddy (`sudo apt install caddy` on Debian 12 and Ubuntu 24.04; the newest
from <https://caddyserver.com/docs/install>), put this into `/etc/caddy/Caddyfile`
and `sudo systemctl reload caddy`:

```caddy
bot.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Then `TRUST_PROXY=true` and `PUBLIC_URL=https://bot.example.com` in `.env`, and
`sudo systemctl restart telebatch`.

nginx works too; switch buffering off for the live view:

```nginx
location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 120s;
}
```

## Windows VPS over Remote Desktop, or any Windows PC

Everything is in [deploy/windows](../deploy/windows). In PowerShell, in the
TeleBatch folder:

1. **Get TeleBatch.** With git: `git clone https://github.com/Arvind0099/telebatch C:\telebatch`. As a zip
   from GitHub: unpack it, then `Get-ChildItem -Recurse | Unblock-File` in the
   folder (Windows marks downloaded scripts and may refuse to run them).
2. **Install:**

   ```powershell
   powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1
   ```

   It looks for Python 3.11 or newer (the `py` launcher or `python`) and ffmpeg.
   Whatever is missing it offers to install with winget (`Python.Python.3.13`,
   `Gyan.FFmpeg`), only after you say yes; winget may ask you to accept its terms
   the first time. Then it creates `.venv`, installs the requirements (they bring
   deno; where they can't, node 22+ is used, or it offers `DenoLand.Deno`) and copies
   `.env.example` to `.env`. Older Windows Server versions
   have no winget: install [Python](https://www.python.org/downloads/windows/) (tick
   "Add python.exe to PATH") and [ffmpeg](https://ffmpeg.org/download.html) yourself
   and run the script again. `-Upgrade` updates the packages later (yt-dlp above all).
3. **Fill in `.env`:** `notepad .env`.
4. **Test and start:**

   ```powershell
   deploy\windows\run.bat check
   deploy\windows\run.bat
   ```

   `run.bat` (double-click works too) runs `start.ps1`, which starts TeleBatch again
   after a crash and stops it cleanly with Ctrl+C. The dashboard is at
   <http://localhost:8080> in the browser of that machine.

### Keep it running after you leave Remote Desktop

*Disconnecting* (closing the Remote Desktop window) keeps your session and
`run.bat` running. *Signing out* ends them, and so does every restart of Windows,
for example after updates. To start TeleBatch with Windows whether anyone is
signed in or not, run this once in an **elevated** PowerShell (right-click,
"Run as administrator"):

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\autostart.ps1
```

It registers the scheduled task "TeleBatch": at startup, "run whether user is
logged on or not" without storing your password (S4U: your account's rights on
this computer, none on network shares), no time limit (Task Scheduler otherwise
stops tasks after three days), started again after a failure. `-WhatIf` shows what
it would do, `-Remove` undoes it. Afterwards:

```powershell
Get-ScheduledTask TeleBatch | Get-ScheduledTaskInfo   # state
Stop-ScheduledTask TeleBatch                          # stop (a hard stop: the queue continues next time)
Start-ScheduledTask TeleBatch
Get-Content -Wait data\telebatch.log                  # the log
```

The same by hand: Task Scheduler, *Create Task*: "Run whether user is logged on or
not" and "Do not store password"; trigger *At startup*; action `powershell.exe`
with `-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File
C:\telebatch\deploy\windows\start.ps1`; under *Settings* untick "Stop the task if it
runs longer than". If the task doesn't start with a logon error, the account lacks
the right to "log on as a batch job": use an administrator account, or untick
"Do not store password".

**Or as a Windows service with [NSSM](https://nssm.cc/)** (run as administrator):

```powershell
nssm install TeleBatch C:\telebatch\.venv\Scripts\python.exe -m telebatch
nssm set TeleBatch AppDirectory C:\telebatch
nssm set TeleBatch AppStopMethodConsole 40000   # 40 s to save the queue (the default is 1.5 s)
nssm start TeleBatch
```

A service runs as LocalSystem unless you set another account
(`nssm set TeleBatch ObjectName .\youruser yourpassword`).

When TeleBatch is killed from outside (Task Manager, the task's Stop), the
programs it started end with it: Windows doesn't do that by itself, so TeleBatch
and `start.ps1` hold them in a job object that is closed with them. A stopped task
leaves no hidden copy behind that would run twice with the next one.

### The dashboard from other computers

Windows Firewall blocks it (if Windows asks whether Python may use the network the
first time, *Cancel* keeps it that way). Either open it in the browser inside the
Remote Desktop session, or let the port in, best only from your own address:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\autostart.ps1 -OpenPort 8080 -From 203.0.113.7
```

Your provider's firewall (often called a security group) must let it in too. This
is plain HTTP: a strong `ADMIN_PASSWORD`, or HTTPS through Caddy for Windows
(`caddy.exe` with the Caddyfile [above](#https-without-docker), `TRUST_PROXY=true`).

### Windows notes

* Don't let the PC sleep: Settings, System, Power, "Sleep: never" (or
  `powercfg /change standby-timeout-ac 0`).
* `start.ps1` turns QuickEdit off for its window: a click into a console window would
  otherwise pause the bot's output, and with it the log.
* uvloop doesn't run on Windows; asyncio's own loop does the job (the log says so).

## Heroku

Heroku runs the Docker image (`heroku.yml`, container stack). Deploy with the
button in the README. For a fork of your own, put this in its README (with your
fork in place of `YOUR_NAME/YOUR_REPO`; the repository must be public):

```markdown
[![Deploy to Heroku](https://www.herokucdn.com/deploy/button.svg)](https://www.heroku.com/deploy?template=https://github.com/YOUR_NAME/YOUR_REPO)
```

or with the CLI:

```bash
heroku create my-telebatch --stack container
heroku config:set API_ID=… API_HASH=… BOT_TOKEN=… OWNER_ID=… STORAGE_CHAT=… \
  MONGO_URI=… ADMIN_PASSWORD=… TRUST_PROXY=true HEAVY_SLOTS=1
git push heroku main
heroku ps:type web=basic
heroku logs --tail
```

What to know (<https://devcenter.heroku.com/articles/dyno-types>):

* **Dyno type.** *Eco* ($5 a month for 1,000 dyno hours, shared by all your Eco
  dynos) **sleeps after 30 minutes without web traffic**: the bot then stops
  answering until someone opens the dashboard. *Basic* ($7 a month, 512 MB) never
  sleeps; `app.json` picks it. Standard-2X (1 GB) fits `HEAVY_SLOTS=2`.
* **The disk is wiped** whenever the dyno restarts, and Heroku restarts every dyno
  at least once a day (every 24 hours plus up to 216 random minutes), and at every
  deploy or settings change. So set **`MONGO_URI`**: the queue then continues after
  each restart. Without it the library comes back from the newest Telegram backup,
  but an unfinished queue is lost, and so are the API keys of your programs (a
  backup never carries them). The *System* and *Queue* pages count down to the next
  daily restart (Heroku sets `DYNO`).
* **MongoDB Atlas, free:** at <https://www.mongodb.com/cloud/atlas> create a free
  cluster (M0, 512 MB, enough for a large library). *Database Access*: a user with
  a long random password. *Network Access*: allow `0.0.0.0/0`, because Heroku's
  addresses change. *Connect, Drivers*: copy the `mongodb+srv://…` string (with the
  password filled in) into `MONGO_URI`.
* **TRUST_PROXY=true** (set by `app.json`): Heroku's router is a proxy.
* **Keep preboot off** (it is off unless you turn it on): with it the new dyno starts
  while the old one still runs, and would resume the old one's queue.
* **Stopping:** Heroku gives a process 30 seconds after `SIGTERM`; TeleBatch saves its
  queue in that time.
* **Starting:** a web dyno must open its port within 60 seconds. The image first
  fetches the newest yt-dlp (40 seconds at most); if the log shows `R10 Boot
  timeout`, set `UPDATE_YTDLP=false`.
* The dashboard is at the app's address, `https://<app>-<id>.herokuapp.com`
  (`heroku apps:info` shows it). Put it into `PUBLIC_URL`.

## Render

[render.yaml](../render.yaml) is a Blueprint for a Docker web service. Deploy with
the button in the README; for a fork of your own (with your fork in place of
`YOUR_NAME/YOUR_REPO`):

```markdown
[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/YOUR_NAME/YOUR_REPO)
```

or in the Render dashboard: *New*, *Blueprint*, your repository. Render asks for
the secrets (`sync: false`) and makes a random `SECRET_KEY` (`generateValue`).

What to know (<https://render.com/docs/free>, <https://render.com/docs/disks>):

* **The plan.** The Blueprint asks for `0.5c-512mb` (paid). The **free** instance
  sleeps after 15 minutes without a visit (the bot stops answering until the
  dashboard is opened, which takes about a minute), has no persistent disk, and
  Render may restart it at any time. Fine for a try, not for a bot people rely on.
* **The disk is wiped** at every deploy and restart. Set **`MONGO_URI`** (a free
  Atlas cluster, as for [Heroku](#heroku)), or attach a **persistent disk** at
  `/data` (paid instances only; see the commented lines in `render.yaml`).
* **Deploys overlap.** Without a disk Render starts the new copy, sends traffic to
  it, and stops the old one about a minute later, so for that minute two copies
  run. Deploy when no batch is running. With a disk Render stops the old copy
  first. `autoDeployTrigger: off` (Render's advice for Deploy buttons) means a push
  doesn't deploy by itself: use *Manual Deploy*.
* `/health` is the health check, `TRUST_PROXY=true` is set, and `PORT` comes from
  Render (10000).
* The dashboard is at `https://<name>.onrender.com`. Put it into `PUBLIC_URL`.

## Termux (Android)

An old phone on a charger and Wi-Fi makes a small server. Install Termux from
F-Droid or its GitHub releases (the Google Play build is experimental), then:

```bash
pkg upgrade
pkg install git
git clone https://github.com/Arvind0099/telebatch ~/telebatch
bash ~/telebatch/deploy/termux/install.sh
nano ~/telebatch/.env
```

[deploy/termux/install.sh](../deploy/termux/install.sh) installs Python, ffmpeg,
git, tmux, node (`nodejs-lts`, for YouTube) and a C compiler (`clang`, `make`,
`pkg-config`), because some packages are built on the phone: aiohttp and its
helpers, PyTgCrypto, brotli and pycryptodomex (a few minutes, once). psutil comes
from Termux itself (`python-psutil`): its own source refuses to build on Android,
so the virtual environment is made with `--system-site-packages` to see it. uvloop
is left out (asyncio's own loop runs instead), and so is yt-dlp's `deno` extra (no
build for Android; node runs YouTube's JavaScript). The `.env` it creates has
`HOST=127.0.0.1` and `HEAVY_SLOTS=1`.

**Run it** so that it survives closing Termux:

```bash
termux-wake-lock
tmux new -s bot "cd ~/telebatch && .venv/bin/python -m telebatch"
```

Leave tmux with Ctrl+B, then D; come back with `tmux attach -t bot`.

**Or as a service** with termux-services: `bash deploy/termux/install.sh --service`,
close Termux completely and open it again, then `sv-enable telebatch` (it starts
now and whenever Termux starts; `sv down telebatch` stops it cleanly). The log is
in `$PREFIX/var/log/sv/telebatch/current`. With the Termux:Boot app, Termux itself
starts when the phone does.

**Keep Android from stopping it:**

* `termux-wake-lock` (or *Acquire wakelock* in Termux's notification) keeps the
  phone from putting Termux to sleep; the service does it by itself.
* Settings, Apps, Termux, Battery: *Unrestricted* (no battery optimisation). Some
  makers add their own app killers on top; look up your phone model.
* Android 12 and newer may end programs started inside Termux
  ("Process completed (signal 9)"). Newer versions have Developer options,
  *Disable child process restrictions*; for older ones see
  [termux-app#2366](https://github.com/termux/termux-app/issues/2366).

The dashboard is at <http://127.0.0.1:8080> in the phone's browser. Android hides
most system numbers from apps, so the CPU figure there stays at 0.

## Why not Vercel

Vercel runs *functions*: a request comes in, a function answers, and the function
ends. TeleBatch can't be cut up like that:

* **No process that keeps running.** The bot holds one connection to Telegram (MTProto)
  for as long as it runs and waits for messages on it. A Vercel function ends after
  its answer and may run at most a few minutes (300 seconds on Hobby, 800 on Pro;
  <https://vercel.com/docs/functions/limitations>). A lecture often takes longer
  to download than that.
* **No long-running programs.** Downloads and splitting run yt-dlp and ffmpeg for
  minutes or hours, far longer than a function may live, and there is no ffmpeg to
  begin with.
* **No disk that stays.** The queue, the database and half-finished files need a
  folder that is still there in an hour.
* **No scheduler.** Fair slots, retries and the saved queue live in the memory of one
  running process.

Use a platform that runs a container all the time instead: [Render](#render) (paid
instance), [Heroku](#heroku) (Basic dyno), Railway, Koyeb or Fly.io (with a volume
or `MONGO_URI`; check their current limits and prices), or a small
[VPS](#docker-compose-on-any-vps). The dashboard itself can't move to Vercel
either: it is served by the same process.

## JavaScript for YouTube

Since November 2025 yt-dlp needs a JavaScript runtime to solve YouTube's challenges;
without one YouTube gives only some formats, or none. yt-dlp supports deno 2.3 or
newer (its default), node 22 or newer, QuickJS and bun.

`JS_RUNTIMES=auto` (the default) looks in the virtual environment and on `PATH`
and lets yt-dlp use what it finds, so node works without deno. The start-up log and
`python -m telebatch check` name the runtime, or say what is missing (an old node
is named as too old). `JS_RUNTIMES=node`, or `node:/opt/node/bin/node`, uses exactly
that one; `none` turns JavaScript off. Install one:

| Where | How |
|---|---|
| Docker | the image brings deno |
| Linux, macOS, Windows | `requirements.txt` brings deno into the virtual environment (`yt-dlp[default,deno]`; the `deno` package has builds for x86-64 Linux, macOS and Windows, ARM64 Linux and macOS) |
| Linux where pip brought none | `deploy/linux/install.sh` installs deno, or install node 22+ |
| Windows where pip brought none | `winget install DenoLand.Deno` (install.ps1 offers it) |
| Termux | `pkg install nodejs-lts` (install.sh does it, and leaves deno out: it has no build for Android) |
| anywhere | <https://docs.deno.com/runtime/getting_started/installation/> |

## The PDF watermark (optional)

The PDF watermark ([CONFIGURATION.md](CONFIGURATION.md#post-processing-the-pdf-watermark))
needs pikepdf, an optional package (about 20 MB, loaded only while a PDF is marked).
Without it everything else works and PDFs are uploaded unmarked, with a warning;
`python -m telebatch check` says whether it is there.

| Where | How |
|---|---|
| Docker, Heroku | the image has it. `docker build --build-arg PDF_WATERMARK=false .` leaves it out |
| Linux without Docker | `sudo /opt/telebatch/.venv/bin/pip install -r /opt/telebatch/requirements-pdf.txt`, then `sudo systemctl restart telebatch` |
| Windows | `.venv\Scripts\python -m pip install -r requirements-pdf.txt` in the TeleBatch folder, then start it again |
| Termux | pikepdf has no ready-made build for Android: leave the watermark off |
| installed as a package | `pip install ".[pdf]"` in the checkout (the `pdf` extra) |

## Moving to another server

1. `/backup` on the old one.
2. Stop the old bot. Two bots with one token disturb each other.
3. Start the new one with the same settings and an empty data folder. It restores
   the pinned backup by itself and, with MongoDB, fetches what is newer. Settings
   changed with `/control` or on the *Settings* page travel with the database.

Merging two libraries: reply to a backup file with `/restore`. It only adds.
