# Architecture

One process, one event loop, small modules with one job each.

```
telebatch/
  __main__.py      run | demo | check
  config.py        every setting, validated once; TUNABLES = the live ones
  app.py           wires everything, start and clean stop
  log.py           logging on its own thread, masked, with a memory ring for the dashboard
  cookies.py       the owner's cookie jar for yt-dlp: cleaned, summarised, never shown
  core/
    models.py      Job, Run (a submitted batch), Progress (with its stage), Outcome
    live.py        live settings: Setting, LiveSettings (registry + store), Runtime (what code reads)
    scheduler.py   decides what runs; every job ends exactly once
    batchfile.py   parsing batch files (several batches, JSON), pure functions
    variables.py   {{NAME}} in links, headers for listed domains, values never shown
    errors.py      permanent or transient? what does the user read?
    apibatches.py  batches sent by programs (/api/v1): caps, state, the finished callback
    holds.py       sites that refuse the server: their links wait (YOUTUBE.md)
    eta.py         time left: Rate, Pace, batch_eta (pure)
    failkinds.py   eight kinds of failure for the Failed page, its charts and the failure card (pure)
  sources/         link → file on disk (plugins)
  postprocess/     change a downloaded file before the upload: the PDF watermark, plugin processors
  storage/         file → Telegram channel (or a folder in demo mode)
  db/
    schema.py      tables, triggers, migrations
    sqlite.py      threads and transactions
    store.py       everything the bot may ask of the database
    sync.py        SQLite ⇄ MongoDB
    remote.py      MongoDB, and a fake one for tests
    apitables.py   the API's two tables: keys (hashed) and sent batches
  bot/             commands, buttons, the live card and the failure card, /control
  web/             dashboard: server, API, static files; apiv1.py + apikeys.py: the key-only API
  utils/           processes, network guard, caches, masking, text, clock (TIMEZONE),
                   hlsgaps (HLS pieces a server no longer has), jsruntime (JavaScript
                   for yt-dlp), host (where it runs), winjob (Windows)
deploy/            Docker entrypoint, systemd unit, install scripts for Linux, Windows,
                   Termux; Caddy (docs/DEPLOY.md)
```

## The life of a file

1. `Scheduler.submit_many` (a file of several batches; `submit` is one) finds or makes
   every batch of the file in one transaction (a locked one: nothing at all), writes all
   their jobs to the `queue` table in one go, **then** keeps them in memory.
2. `_admit` asks the library in chunks (memory cache, then SQLite) and settles known
   files in one transaction. The rest goes into a line per user, per lane.
3. The dispatcher gives a free download slot to the next user's next file. It never
   awaits, so it needs no locks.
4. A worker asks the best source to fetch into the job's own folder. If a source says
   `UnsupportedURL`, the next one tries.
5. If a processor wants the file (the PDF watermark, a plugin), it waits for a
   processing slot: the download slot is already free for the next file. Processing
   can change the file but never fail it (`postprocess/__init__.py`).
6. The finished file waits in a bounded line for an upload slot. Files waiting for
   or in processing count toward that bound (`READY_LIMIT`).
7. After the upload the job is closed *first* and then recorded: file, batch entry,
   event and removal from the queue in one transaction.

## Settings: environment and live

`App.env` is the frozen `Settings` from the environment. `App.live` is the registry
of live settings (`config.TUNABLES`, one `Setting` per line) holding only what was
changed, stored as kv rows `setting:<key>`. `App.settings` is a `Runtime` view over
both: a changed live setting gives its value (scaled, `job_timeout` in seconds),
everything else the environment's. Scheduler, sources (`ctx.settings`), storage and
handlers all read `app.settings.X` at the moment they use it, so they need no code
to follow a change.

```
/control (bot/control.py), Settings page (PATCH /api/settings)
    → LiveSettings.set → parse → kv row (outbox → MongoDB) → memory → on_change callbacks
/watermark, the System page's watermark card (PUT /api/postprocess)
    → postprocess/options.check (all of them first) → LiveSettings.set / reset
sync pull that merged kv rows, /restore → SyncEngine.after_merge → LiveSettings.reload
```

`web=False` on a `Setting` keeps it off the dashboard (the API answers 404 for it):
for anything a stolen dashboard session must not reach.

Callbacks do what reading on use can't: the slot keys wake the dispatcher (a raise
starts work at once; nothing running is stopped by a lowering), `log_level` sets
the root logger, `timezone` the clock. The live settings are loaded right after the
database opens, before the scheduler exists; a pull that brings settings applies
them before `sync.ready`.

## Time left

The unit of work is a file, and parts of running files count: a batch of hour-long
videos has an estimate about a minute after the first bytes move, not after three files.

* Every job keeps `work` = (downloaded, uploaded), each 0..1 (`Job.work_done`), and it only
  rises: a retry, the next source or yt-dlp's second stream start a tool at 0 % again.
* `Scheduler._close` credits each job once, to its run's and to the scheduler's `Pace` of
  its lane: an upload is (1, 1), anything else only what it really did. A file that was in
  the library or a dead link is (0, 0), so it can't make the rest look fast.
* A `Rate` is the work gained over the last 15 minutes, measured up to *now*: when nothing
  moves, the time left grows. Download and upload are measured apart and the slower one
  decides; the uploads only count after three of them (or once everything is downloaded),
  because the first ones trickle in behind the downloads. Videos and documents are
  separate lanes; the slower lane decides, and documents never stand in for videos that
  haven't moved yet ("estimating").
* A task measures every 5 s (`Scheduler.measure`), never a request: `run.eta_s`,
  `run.eta_rough` and `scheduler.estimate` are what cards and the dashboard show.

## Progress and failures

`Progress.stage` says what a file is doing: `preparing`, `downloading`, `processing`,
`retrying`, `waiting` or `uploading` (`queued` before it starts). Sources and storage set
it with `progress.start(phase, stage=…)`; a plugin that doesn't gets one from the job's
state and phase (`stage_of`, the one place that decides it). A step that moves no bytes
uses `progress.hold(phase, stage)`, which keeps how far it got and sets speed and time
left to 0, so no frozen speed stays on the card.

A failed file is appended to its run (`run.failures`, in `_close`: no link, the reason
already masked). The reporter shows them on **one failure card** per batch: sent at the
first failure, edited at most every 30 s with counts by kind (`core/failkinds.py`) and the
8 newest, closed when the batch ends, is stopped or the bot restarts. A card the user
deleted is never sent again. When the batch ends, its failed files come as a `.txt` with
their links, read from the database by batch id and start time.

## Rules worth keeping

| Rule | Why |
|---|---|
| `_close` is the only place that ends a job, and it runs before any await | a cancel, a failure and a success can arrive in the same moment; one must win |
| An upload Telegram accepted is always recorded, even during a cancel or shutdown | otherwise the file is in the channel and nobody knows |
| While stopping, nothing is settled | the saved queue is what the next start continues from |
| A slot belongs to a task (`_start`), not to a job | a job has up to three tasks, download, processing and upload; sharing one release once leaked upload slots |
| A file is ready (uploadable) only after post-processing; the download slot is free before processing starts | the uploader takes a ready file at once, so a half-changed file would go out; a slot held through processing leaves the downloads idle |
| Post-processing never fails a file and never replaces it before checking the result | a skipped or broken step uploads the original; a watermark is not worth a lost file |
| The claim on a file (`_active_files`) is kept until its upload is recorded | in between, a second batch would neither find it in the library nor see it running |
| Every job has its own folder, removed when it ends | nothing to clean up by name |
| `asyncio.timeout`, never `wait_for` | on Python 3.11 `wait_for` can swallow a cancel |
| Batch files are read only by `core/batchfile.parse_batch`, in a thread | the bot and the dashboard can't disagree about a file; 5,000 lines must not stop the loop |
| One transaction finds or makes every batch of a file | a locked batch must refuse the whole file, not leave half of it queued |
| A link in two batches is two jobs, one per batch, never one job with a list | the scheduler fetches it once (`_active_files`) and links it into both |
| The batches of one submission are admitted one after the other, by one task | parallel ones interleave their chunks in the user's line |
| Every job carries `seq`, its place in the submission | batches saved together have the same `updated_at`; `seq` keeps the file order through a restart |
| `in_thread` instead of `to_thread` where files are created | a cancelled `to_thread` keeps running behind your back |
| No aggregate query over big tables while serving a request | lists read `batch_stats` |
| Deleting is marking (`deleted = 1`) | an absent row says nothing; a marked one can be merged |
| Times are stored as Unix seconds and turned into text only on the way out, in `TIMEZONE` (`utils/clock.py`; `core.js` in the browser) | one clock for logs, dashboard and messages; old rows never need converting, and nothing is converted twice |
| Read a live setting when you use it (`app.settings.X`, `ctx.settings.X`); never copy it into a constant, a default argument or an attribute set in `__init__` | a copy freezes it: `/control` would show one value and the code use another |
| Where one decision reads a live value twice (a retry loop and its "last try" check), read it once into a local | a change half-way would mix two values in one decision |
| A setting is checked, then stored, then used; a failed store changes nothing | what the panel shows as saved is what survives a restart |
| Reset writes a tombstone, never a DELETE | in a newer-wins merge an absent row says nothing; an older copy would come back |
| Per-day numbers count days of the zone (`clock.day_start`), never `ts // 86400` or `date(ts, 'unixepoch')` | those are UTC days: one evening would be split over two bars |
| Nothing connects to the database before `open()`; files are checked, restored or repaired only before it | a connection creates the file, and an early one stops the backup from being restored onto a fresh disk. An open file can't be replaced safely |
| A downloaded backup or a damaged file is checked and salvaged, never used as it is, and never stops the start | one damaged pinned backup would crash every fresh deploy, again and again |
| A start resumes only queue rows of earlier processes (`queue.owner`) | a batch sent while the bot boots would run twice, and its running file would be blamed for a crash |
| An upload Telegram accepted is recorded even when SQLite fails: rescue journal, and MongoDB directly | the outbox lives inside the file that failed |
| A backup is checked before it is pinned, and never made while the file is damaged or a restore is pending | the pinned backup is what every fresh disk restores |
| A link's `{{NAME}}` is filled in only in `Scheduler._fetch`, into `FetchContext.url`; `job.url` keeps it | nothing stored or shown holds a value, and a new token doesn't change a file's identity |
| A variable goes only to the domains listed with it, with the host read strictly before filling; headers are checked again at every redirect | batch files come from other people: a line pointing at their server must not receive your token |
| Text that is logged or shown passes the one masker, `utils.masking.mask` (deployment secrets, then the variables' values, then the rules) | a value known only at runtime has to be hidden in logs, commands and failures too |
| `/api/v1` is its own door: a key in a header, never the session cookie; the dashboard's `/api/*` never accepts a key | a site the admin visits can't ride the cookie into the program API, and a leaked key can't drive the dashboard |
| An API key is stored as its SHA-256 and shown in exactly one answer, after its row is written | a leaked database or log holds nothing usable, and a key that was shown works |
| API batch counts are updated in `store._event`, inside each outcome's transaction | a resumed Run only knows what was left; the row's counters are exact through crashes |
| An API batch's Run is found by its tag (`run_for_tag`), never by run id; `resume` groups by tag, `retry` clears it | run ids change on every resume; a retried file must not count twice |
| `/api/v1` answers 503 until `App.resumed` is set (after the resume step and `ApiBatches.reconcile()`) | a program polling right after a restart sees its batch running again, never "paused" or wrongly "interrupted" |
| An upload kept in the rescue journal is counted for its API batch when the journal is replayed (`store._count_api`, the same helper `_event` uses); until then the batch stays open | the counters stay exact: the upload is in Telegram, its record arrives at the next start |
| A `Deferred` (a site refuses the *server*, not the link) is no outcome: the job goes back to the queue uncounted, unretried, with no failure row, and is marked *queued* in the database | YouTube blocking the server's IP once failed a whole batch within minutes; a crash during the wait must not count as the job's |
| A refused site's links wait in `_held`, put there before any await; the wait ends by its own `call_later` timer (cancelled on stop) or a download of that site that works | the dispatcher has no polling timer, and must not hand the job out again at once |
| "cookies are no longer valid" is matched before "Sign in to confirm" and the plain 403; it marks only the jar generation that run got | YouTube prints both when it rejects a jar that was sent; a run with an old jar must not mark a new one |
| Every job gets its own copy of the cookie jar | yt-dlp writes the jar back when it ends; a shared file is corrupted |
| Missing HLS pieces are left out of a copy of the playlist, never skipped by the tool | yt-dlp with parallel pieces fails at a gap, or fills it with the previous piece's data |
| Missing pieces are looked for only after a download stopped at one | a check up front costs every video thousands of slow requests, for a rare case |
| Only 404/410 means a piece is gone | a 403 (expired signature) or a slow CDN must not cut healthy pieces out |
| After a left-out piece, every AES-128 piece gets its original IV | without an IV attribute the IV is the sequence number, and every later number moved |
| `--enable-file-urls` only for our own copy, whose every address was checked | a remote playlist could name a local file, which would then be uploaded |
| A second run starts in a fresh folder | tools resume pieces by number, and the numbers belong to the old playlist |
| A shared page masks (with the one masker, `utils.masking.mask`: variables' values too) and escapes each value as it goes in (`web/sharepage.py`); the finished page is never run through the masker | the masker knows `cookie:` and long numbers: it would break the page's own CSS and script, and a value that is masked late may already be split over two cells |
| Colours belong to things, not to charts: a stage or failure kind is `data-stage` / `data-k` (`--k0`…`--k8` in `app.css`), the same on every page and on shared pages | a legend learnt once reads everywhere; light and dark are checked once, in one place |
| A stage is decided in one place, `stage_of` in `core/models.py` (a source's own word, else state and phase); the dashboard (`stage` in every job), shared pages and the bot's card show what it says | two copies that drift show one file in two colours |
| Clearing the saved queue takes only rows of other boots (`queue.owner`) that no running batch holds, and records each as cancelled (`_event`) | a batch being submitted or a resume that is starting owns its rows; an API batch of the cleared files must end with exact counts, not stay paused |
| Workers never send Telegram messages; a failure goes onto its run and the reporter shows it on the run's one failure card | a message per failure put 100+ messages in a chat, and each send held its download slot through Telegram's flood waits |
| Work credited to the time left never goes back, and each job is credited once, in `_close` | a falling total makes the rate negative or jump; dead links credited as done make the rest look fast |
| A card's last edit (summary, stopped, restarting) is made under the card's lock, with `closed` set first | an edit already on its way would otherwise land afterwards and overwrite it |
| Test for Windows (`sys.platform == "win32"`), never for `"linux"`; hints about the hosting platform come from `utils/host.py` (`settings.runs_on`) | Termux's newer Pythons say `"android"`; package markers too (`requirements.txt` leaves uvloop out there) |
| System numbers (`utils/system.py`) never raise: what can't be read is 0 | Android hides `/proc/stat` from apps; `/status` and the dashboard must still work |
| On Windows the process sits in a kill-on-close job (`utils/winjob.py`); `/restart` exits with 3 for `start.ps1` to start it again, or (without `start.ps1`) runs the new copy as a child (`app.restart_process`) | Windows has no exec and doesn't end children with their parent: a stopped task would leave a second bot running |
| JavaScript runtimes for yt-dlp are found in one place, `utils/jsruntime.py` (asked for their versions once, at start); yt-dlp's options, `cookies.tools()` (log, `/cookies`, the cookie card, `/api/system`) and `check` all read it, never a path | two lookups would disagree: a deno-only check called node, which yt-dlp was using, missing |

## Stopping

`SIGTERM` → workers are cancelled (children are killed as process groups) → accepted
uploads finish their commit → running jobs are marked as *queued* again → cards say
"saved" → the outbox gets a last push → database, HTTP and Telegram are closed. Each
step has its own time limit.

After a hard kill the jobs that were *running* are still marked so. Each of them gets
one crash; above `MAX_CRASHES` it is recorded as failed. Jobs that only waited are
never blamed.

## Security

* Links: only http(s); private, loopback and link-local addresses are refused at
  every redirect and again at connect time (DNS). yt-dlp gets a check before it
  starts, but follows redirects on its own: keep the bot out of networks with
  sensitive internal services if you don't trust your users.
* Programs are started with argument lists, never through a shell, and the link
  comes after `--`.
* The one run that reads a local file is the download of a repaired HLS playlist
  (`gapfree/` in the job's folder). Every address written into it is a public http(s)
  one, checked by the same guard; tags with any other address are left out.
* Cookies are stored under a `secret:` key: never logged, never in a backup. With
  MongoDB they are in your MongoDB.
* Variables (tokens and keys, [VARIABLES.md](VARIABLES.md)) are stored the same way.
  They are filled into links and sent as headers only for the domains listed with
  them, can be written but never read back (the dashboard and the bot get
  `describe()`, never a value), changing their domains needs the value again, and
  every value is replaced by `<NAME>` in logs, commands and failures. yt-dlp passes
  headers on to every host it contacts during that download: list only trusted sites.
* Dashboard: signed, stateless sessions; a custom header against cross-site requests;
  a strict content security policy; every value is escaped.
* API keys: 256 random bits, stored as SHA-256 and compared with every stored digest in
  constant time; refused in the address; wrong keys braked per address like sign-ins;
  never in logs, messages or backups. No CORS unless `API_CORS_ORIGINS` lists exact
  origins, and never with credentials.
* Shared links (`/s/<token>`, no sign-in): 144-bit random tokens, only their SHA-256
  is stored; a page is a frozen copy with every value masked, links cut to their host
  unless the person asked for them, no settings values, cookies, keys or user ids. It
  is served in a sandbox (`default-src 'none'`, its one script by hash, no referrer,
  `noindex`, no framing), expires (1 h, 24 h or 7 d) and can be revoked on the System
  page. `SHARE_LINKS=false` turns all of it off.
