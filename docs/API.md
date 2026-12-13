# Dashboard API

The dashboard's own API (session cookie) comes first; the API for your own programs
(keys) is further down: [Batch API for your programs](#batch-api-for-your-programs).

Every answer is `{"ok": true, …}` or `{"ok": false, "error": "text for people"}`.
Needed: the session cookie from `POST /login` (form fields `user`, `password`) and, for
everything that changes something, the header `X-Requested-With: telebatch`.

| Method | Path | Input | Result |
|---|---|---|---|
| GET | `/health` | no sign-in | `status`: `ok` or `starting`; `database`: `loading`, `ok` or `damaged` (always 200) |
| GET | `/api/status` | | `runs`, `estimate`, `finished`, `slots`, `system`, `holds` (below) |
| GET | `/api/stream` | | the same as server-sent events, whenever it changes |
| POST | `/api/submit/check` | `text`, `name`, `kind` | what `submit` would queue; writes nothing (below) |
| POST | `/api/submit` | `text`, `name`, `kind`, `quality`, `force` | `id`, `ids`, `total`, `unique`, `batches`, `problems`, `duplicates` |
| POST | `/api/runs/{id}/cancel` | | `cancelled` |
| GET | `/api/runs/{id}/remaining` | `?q=&lane=heavy\|light&offset=&limit=` (≤ 200, default 50) | `files`, `total`, `counts` (below) |
| POST | `/api/jobs/{id}/cancel` | | |
| GET | `/api/batches` | `?q=&order=name\|new\|size&offset=&limit=` (≤ 100) | `batches`, `total`, `totals` |
| PATCH | `/api/batches/{id}` | `name`, `note`, `locked`, any of them | `batch` |
| DELETE | `/api/batches/{id}` | | `removed` |
| GET | `/api/batches/{id}/items` | `?q=&offset=&limit=` (≤ 200) | `batch`, `items`, `total` |
| DELETE | `/api/batches/{id}/items` | `ids` (≤ 1000) | `removed` |
| GET | `/api/batches/{id}/export` | | the batch as a TXT file |
| GET | `/api/search` | `?q=` | `files`, `batches` |
| GET | `/api/failures` | `?q=&reason=&kind=&open=1&offset=&limit=` | `failures` (each with its `kind`), `total`, `summary` |
| POST | `/api/failures/retry` | `ids` | `queued` |
| DELETE | `/api/failures` | | `removed` |
| GET | `/api/history` | `?outcome=&limit=` (≤ 1000) | `events` |
| GET | `/api/logs` | `?since=` | `entries`, `last` |
| GET | `/api/logs/download` | | the masked log file |
| GET | `/api/system` | | sync, backup, users, `settings` (values in use), `shown` (as text), `changed` (keys changed live), `clock`, `database`, `api` (`enabled`, `keys`, `open`), `cookies`, `tools`, `share` (`on`, `active`, `expiry`) |
| GET | `/api/settings` | | `settings`: the live settings, see below |
| PATCH | `/api/settings` | `key` and `value`, or `key` and `reset: true` | `setting`, `changed` (how many are), `clock` |
| POST | `/api/backup` | `force` (optional) | `link`, `size`; 400 with the reason while the library file is damaged or a restore is pending (`force: true` overrides only the latter) |
| POST | `/api/users` | `id`, `note` | |
| DELETE | `/api/users/{id}` | | `cancelled` (their own variables are deleted too) |
| GET | `/api/vars` | | `entries` (the shared variables, never a value), `loaded` |
| PUT | `/api/vars` | `name`, `value`, `hosts`, `header`, `note`, `new` | `name`, `entries` |
| DELETE | `/api/vars/{name}` | | `entries` |
| GET | `/api/keys` | | `keys` (name, hint, who it acts as, times; never the key), `users`, `enabled` |
| POST | `/api/keys` | `name`, `user_id` (optional) | `key`, `entry`: the **only** answer that ever contains a key |
| DELETE | `/api/keys/{id}` | | |
| GET | `/api/apibatches` | `?limit=` (≤ 100) | `batches`: the newest batches from programs, every key |
| POST | `/api/apibatches/{id}/cancel` | | `cancelled`, `batch` |
| GET | `/api/thumbs` | | `thumbs` (`video`, `document`: `set`, `width`, `height`, `size`, `updated`), `own`, `owner_has_own` |
| GET | `/api/thumbs/{kind}.jpg` | | the default thumbnail (404 when none) |
| PUT | `/api/thumbs/{kind}` | the picture itself (jpg, png, webp; ≤ 8 MB) | the same as `GET /api/thumbs` |
| DELETE | `/api/thumbs/{kind}` | | the same as `GET /api/thumbs` (404 when none) |
| GET | `/api/cookies` | | the cookie jar, see below |
| PUT | `/api/cookies` | `text`: a Netscape `cookies.txt` (≤ 1 MB) | the same; 400 not a jar, 413 too big, 503 not saved |
| DELETE | `/api/cookies` | | the same; 404 when none was set |
| GET | `/api/clear` | `?what=queue\|failures\|history\|logs` | `total`, `unit`, `users` (`user_id`, `name`, `count`) |
| POST | `/api/clear` | `what`, `user_id` (`null`: everyone; the log only for everyone) | `removed`, `who`. The queue: running files are cancelled as with `/cancel`, and files an earlier run left for `/resume` are recorded as cancelled too (an API batch of theirs is then `cancelled`) |
| POST | `/api/share` | `kind`, `params`, `links`, `expires` (`1h`, `24h`, `7d`) | `id`, `title`, `live`, `text`, `expires_at`, `expires`, `local` |
| GET | `/api/shares` | | `on`, `shares` (`id`, `kind`, `title`, `size`, `created_at`, `expires_at`) |
| DELETE | `/api/shares/{id}` | | 404 when the link is not active |
| GET | `/api/postprocess` | | `options` (the six `pdf_mark_*` live settings as `/api/settings` lists them: `key`, `label`, `kind`, `value`, `default` from the environment, `changed`, `lo`/`hi`, `choices`, …), `colors`, `pdf_ready` (pikepdf installed), `processors`, `process_slots` |
| PUT | `/api/postprocess` | `{key: value, …}`; `null` puts a key back to its environment value | the same as GET. Everything is checked first: one bad value (400, with the reason) stores nothing; an unknown key is 404; 503 if the database did not answer |
| GET | `/s/{token}` | no sign-in | a shared page |
| GET | `/s/{token}.txt` | no sign-in, `?download=1` for a file | the same as plain text |

## New batch

`text` is the content of a batch file (format: [BATCH_FILES.md](BATCH_FILES.md)), at most
`MAX_BATCH_FILE_MB`. `name` is the batch of lines without a `[[batch name]]` of their own;
empty means *Links YYYY-MM-DD* in `TIMEZONE`. `kind: "json"` insists on JSON (a `.json`
file); otherwise JSON is tried when the text starts with `{` or `[` (not `[[`).

`/api/submit/check` answers `files`, `unique` (files to download), `shared` (links in more
than one batch), `duplicates` (left out), `default_name`, `format` (`txt`/`json`),
`batch_count`, `batches` (`name`, `files`; first 200), `problem_count`, `problems`
(`line`, `where`, `text`, `reason`; first 100), `max_mb` and `max_items`.

`/api/submit` starts one batch per name, all or nothing: a locked batch refuses the whole
file. `id` is the first of `ids`; `problems` are the first 20 as text. A file that is in
two batches is downloaded once. 400: no text, too big, not JSON (`kind: "json"`), no links,
unknown quality, a locked batch.

Thumbnails: `kind` is `video` (videos and audio) or `document`. They are used for users
without a `/thumb` of their own; `own` counts those who have one. 503 if the database did
not answer (nothing was changed).

The cookie jar is described by counts and dates only, never a name or a value: `set`,
`valid`, `total`, `youtube` (YouTube/Google cookies), `login` (YouTube's sign-in
cookies), `expires_at` (the earliest of those), `days_left`, `rejected_at` (when YouTube
called them no longer valid, or `null`) and `tools`: `yt_dlp` (version), `ejs` (version of
yt-dlp's challenge solver, `""` when missing), `js` (the JavaScript runtime yt-dlp uses
under `JS_RUNTIMES`, with its version, like `deno 2.5.6`; `""` when there is none). `/api/system` has the same as `cookies`, and `tools`.

`/api/status` also lists `holds`: sites that refuse this server right now (YouTube
blocking its IP), each with `key`, `site`, `held` (links waiting), `left` (seconds),
`until` and `streak` (waits in a row). See [YOUTUBE.md](YOUTUBE.md).

Times in answers are Unix seconds (UTC). The dashboard formats them in the bot's
`TIMEZONE`, which `/api/system` names in `clock`: `zone`, `label` (`IST`), `offset`
(`UTC+05:30`) and `now`.

`database` in `/api/system`: `state` (`ok` or `damaged`), `reason`, `restore_pending`
(why the last restore did not work, or empty), `last_repair` (`{ts, note}` of the last
repair at start, or null) and `rescued` (uploads kept in the rescue journal since the
start).

Status codes: 400 bad input, 401 sign in, 403 missing header, 404 gone, 409 already
done (or sharing is off, or too many shared links), 410 a shared link that expired,
413 a page too big to share, 429 too many sign-in attempts, 503 starting (or the library
is still loading, or a setting the database did not save).

Variables are write-only. An entry of `/api/vars` is `name`, `scope`, `declared` (by a
plugin), `set`, `secret`, `label`, `help`, `preview` (`••••` plus the last 4 characters
of values with 16 or more), `length`, `hosts`, `header`, `note`, `updated`. In `PUT`, a
field left out stays as it is; `value` may be left out (or empty) only while `hosts`
(compared as a set) and `header` stay the same. `hosts` is a list or a text with commas
or spaces. `new: true` answers 409 if the name exists; a database that did not answer
gives 503 and changes nothing. See [VARIABLES.md](VARIABLES.md).

## The queue

`/api/status` (and every `/api/stream` message):

* each of `runs` has `left` `{total, heavy, light}` (open files; heavy = videos, light =
  documents), `eta` (seconds, `null` while unknown, `0` when nothing is open) and
  `eta_rough` (`true`: an early estimate, fewer than three uploads so far). Its `jobs`
  list the active ones and the first 40 waiting; `hidden` counts the rest.
* each job has `stage`: `queued`, `preparing`, `downloading`, `processing`, `retrying`,
  `waiting` (for an upload slot) or `uploading`, and for uploads `part` of `parts`
  (0 = none).
* each job has `state`: `queued`, `downloading`, `processing` (downloaded; being
  post-processed, e.g. the PDF watermark, or waiting for it), `ready` or `uploading`.
* `slots` has `heavy`, `light`, `process` (post-processing, both lanes together) and
  `upload`, each with `busy`, `limit` and `waiting`.
* `estimate` `{eta, rough, left}` is the same over everything running: the batches share
  the slots, so one pace counts for all of them.

The estimate is measured every 5 s by the bot itself, not per request. It counts parts of
running files, times downloads and uploads apart (the slower decides) and videos apart
from documents. Files that were already in the library or failed at once count as no
work, so a row of dead links doesn't make the rest look fast.

`/api/runs/{id}/remaining` lists every open file of a running batch in batch order,
50 at a time: `files` `[{id, position, title, lane, quality, state, stage}]`, `total`
(after `q` and `lane`), `offset`, `limit` and `counts` `{heavy, light}` of the whole
batch. `q` is a case-blind search over number, title and batch name. No links: one can
carry a token. 404 `That batch is not running any more.` once it has ended.

## Live settings

Each item of `settings` (and the `setting` a PATCH answers with) is

```json
{"key": "heavy_slots", "label": "Big downloads at once", "short": "Big downloads", "group": "Speed",
 "kind": "int", "help": "…", "lo": 1, "hi": 32, "step": 1, "unit": "", "zero": "", "choices": [],
 "value": 3, "shown": "3", "default": 2, "shown_default": "2", "changed": true, "env": "HEAVY_SLOTS"}
```

`kind` is `int`, `bool`, `choice`, `text` or `ids`. `value` is in the unit shown
(`job_timeout` in minutes). A PATCH is checked with the same rules as the environment
variable: 400 with a message for people when the value is refused, 404
`Unknown setting.` for anything that is not a live setting of the dashboard
(credentials, chats, `ALLOW_PRIVATE_URLS`, `TRUST_PROXY`, settings only the bot
shows), 503 when it could not be stored. Then nothing was changed. `reset: true`
goes back to the environment's value.

## The Failed page's summary

`summary` in `/api/failures` holds `total`, `unresolved`, `last`, `batch_count`, and:

* `kinds`: every kind from `core/failkinds.py` in its fixed order, each `kind`, `label`,
  `count` and `colour` (0–8, the chart colour `--k0`…`--k8`; `other` is 0);
* `days`: the last 14 days of `TIMEZONE`, oldest first, each `day` (`YYYY-MM-DD`),
  `start` (Unix seconds of its local midnight) and `count`;
* `reasons` (`reason`, `count`, `kind`), `batches` (`batch`, `count`) and `stages`
  (`download`, `upload`, `resume` → count).

It is cached for 3 seconds and cleared whenever a failure is added, retried or cleared.

## Shared links

`POST /api/share` makes a read-only copy of a page *as it is now* and answers with a
link this bot serves itself (`/s/<token>`, plus `.txt`). No outside service is used.

| `kind` | `params` | Links included when `links: true` |
|---|---|---|
| `queue` | `run_id` (one batch) | never |
| `library` | `q`, `order` | – |
| `batch` | `id` | the source links, and the text version is a batch file |
| `failures` | `q`, `reason`, `kind`, `open` | the source links |
| `failure` | `id` | the source link; the masked command is always there, its links cut to the host without `links` |
| `logs` | `q`, `levels` (list) | never; links in log lines are always cut to their host |
| `history` | `q`, `outcomes` (list), `limit` | – |
| `system` | | never |

* Without `links`, every link is cut to its host (`https://cdn.example.com/…`): a
  path or query can carry a key no masking rule knows.
* Every value is masked (cookies, tokens, keys, the secrets of this deployment) and
  HTML-escaped as it goes into the page. Never shared: settings values, cookies, keys,
  user ids (people are shown by their note or role).
* `expires` defaults to `SHARE_EXPIRY` (`24h` for the log). Only the SHA-256 of the
  token is stored: a lost link cannot be shown again, only revoked.
* `local` is true when the address only works on this machine or network; set
  `PUBLIC_URL` to the address people reach the bot at.
* A page served at `/s/` has its own content security policy: `sandbox`, no
  connections, only its own script (by hash), no referrer, `noindex`.

# Batch API for your programs

Other programs (a script, a CI job, a scraper, another bot) can queue batches over
HTTP, follow them and cancel them, without Telegram and without the dashboard's
session. A batch sent this way is an ordinary batch: fair share with everybody else,
a status card in the chat of the person the key acts for, the saved queue, resume
after a restart. It needs the dashboard (`ADMIN_PASSWORD`), because keys are made
there, and `API_ENABLED` (on by default).

## Keys

* *System → API access → New key*. Give it a name (the program that will use it) and
  the person it **acts as**: an owner, a sudo user or someone you `/allow`ed. Its
  batches are that person's: `/status`, `/cancel` and the card's Cancel button work on
  them as usual.
* The key (`tbk_…`, 256 random bits) is shown **once**. TeleBatch keeps only its
  SHA-256: lost means delete it and make a new one. At most 20 keys.
* Deleting a key stops it at once (the next request gets 401). Batches it already sent
  keep running; cancel them first if you want them gone. Removing the person
  (dashboard or `/deny`) cancels their batches, and the key answers 403.
* Keys and the records of sent batches are copied to MongoDB but are **never in a
  backup**: a backup made before a key was deleted must not bring it back. Without a
  kept disk or MongoDB (Heroku without `MONGO_URI`) they are gone after a restart,
  like the queue.
* A key is a password. Keep it in the program's environment, not in its code, and
  never in a web page: every visitor could read it.

## Sending the key

```
Authorization: Bearer tbk_…        or        X-API-Key: tbk_…
```

Never in the address: `?key=`, `?api_key=`, `?token=` and friends are refused with
400, because addresses end up in proxy logs and browser histories. No cookie and no
`X-Requested-With` are needed. The two doors stay apart: `/api/v1` ignores the
dashboard's session, and the dashboard's `/api/*` ignores keys.

## Endpoints

| Method | Path | Input | Answer |
|---|---|---|---|
| GET | `/api/v1/me` | | `key` (`id`, `name`, `hint`, times), `acts_as` (`owner`, `sudo`, `user`), `limits`, `open` (`batches`, `files`) |
| POST | `/api/v1/batches` | JSON below; header `Idempotency-Key` (optional) | **202** `batch`, `problems`, `duplicates`, header `Location` |
| GET | `/api/v1/batches` | `?state=open\|finished\|all&limit=&offset=` (limit ≤ 100) | `batches` (this key's, newest first), `total`, `offset`, `limit` |
| GET | `/api/v1/batches/{id}` | | `batch` |
| DELETE | `/api/v1/batches/{id}` | | `result: "cancelled"`, `cancelled` (files), `batch` |
| GET | `/api/v1/batches/{id}/files` | `?offset=&limit=` (≤ 200) | `files` (title, kind, size, `parts` with their Telegram `link`), `total` |

A key sees only the batches it sent; another key's batch is 404, as if it did not
exist. `/files` lists the library batch the files went into, so a name you used
before also shows what was stored under it earlier. Source links are never in an
answer: they can carry tokens.

### POST /api/v1/batches

| Field | Default | |
|---|---|---|
| `name` | required | the batch name. The name of a batch in the library adds to it (a locked one: 409) |
| `text` | one of the two | a whole batch file, read exactly as from Telegram or the dashboard: lines `Title: https://…` or JSON ([BATCH_FILES.md](BATCH_FILES.md)). At most `MAX_BATCH_FILE_MB`. One request is one batch: a text with several (`[[name]]` lines, JSON `"batch"` entries) is refused with 422 and their `batches`; send one request each |
| `format` | detected | `"txt"` or `"json"`, for `text` |
| `links` | one of the two | a list of 1 to `MAX_BATCH_ITEMS` entries: `"https://…"`, `"Title: https://…"` or `{"url": …, "title": …}` |
| `quality` | `"720"` | `360`, `480`, `720`, `1080`, `best`, `audio` (`"1080p"` and numbers work too). Fixed, so a program gets the same result whoever it acts for |
| `force` | `false` | download again even if the library has the file |
| `notify` | `true` | a status card in the person's Telegram chat |
| `check` | `false` | only read and count: **200** `checked`, `total`, `problems`, `duplicates`; nothing is stored or started |

Links that are no links become `problems` (at most 20, secrets masked), repeated ones
count as `duplicates`. When nothing usable is left the answer is 422.

**Idempotency-Key**: send any text up to 200 characters (a job id, a UUID). The same
key with the same header within 24 hours gets the batch made the first time, with
**200** and `"replayed": true`, instead of a second batch: safe to repeat after a
network error. The body of the repeat is not compared. Only a digest of the header is
stored.

### A batch

```json
{"id": "3f9c2a7d1b6e4f08", "name": "Course notes", "library_batch_id": "9a1e0c…", "quality": "720",
 "force": false, "key": "Nightly sync", "state": "running", "total": 2, "settled": 1, "percent": 50.0,
 "counts": {"uploaded": 1, "existing": 0, "failed": 0, "cancelled": 0},
 "created": "2026-12-13T10:15:00Z", "finished": null, "created_at": 1797156900.0, "finished_at": null,
 "note": "", "active": {"downloading": 1, "processing": 0, "ready": 0, "uploading": 0}, "eta_seconds": 40}
```

Times come twice: ISO-8601 in UTC (`created`, `finished`) and Unix seconds
(`created_at`, `finished_at`), like every other TeleBatch answer. `active` and
`eta_seconds` are there only while the batch runs; `eta_seconds` is the time left the
bot measures for the dashboard (from the work done in the last minutes), 0 while it is
not known yet. The counts are exact, also across
restarts and crashes: each outcome is counted in the database transaction that
records it.

| State | Meaning |
|---|---|
| `queued` | accepted, nothing has started yet |
| `running` | files are being checked, downloaded or uploaded |
| `paused` | saved at a restart; continues by itself after the start (or with `/resume` when `AUTO_RESUME=false`). Also a batch with an outcome the database could not write down (a damaged or full disk): an upload is kept in the rescue journal, and both are counted at the next start |
| `done` | every file has an outcome. **Can include failed files**: read `counts.failed` (the Failed page retries them, as a new batch) |
| `cancelled` | cancelled by the program, on the dashboard, in Telegram, or because the person lost access |
| `interrupted` | some files were lost at a restart (no MongoDB on a wiped disk); `note` says so |

`DELETE` cancels what is still open; uploads Telegram already accepted stay. A
`paused` batch can be cancelled once it runs again; a finished one answers 409.

### Status codes

Every answer is `{"ok": true, …}` or `{"ok": false, "error": "text for people"}`.

| Code | When |
|---|---|
| 200, 202 | fine; 202: queued (header `Location` points at the batch) |
| 400 | bad input, or the key in the address |
| 401 | no key or a wrong one (header `WWW-Authenticate: Bearer`) |
| 403 | the person the key acts for has no access any more |
| 404 | no such batch (or another key's), unknown path, or `API_ENABLED=false` |
| 409 | the batch in the library is locked, the batch is over already, or paused |
| 413 | too large (`MAX_BATCH_FILE_MB`, 8 MB per request) |
| 422 | no usable link, or a `text` with several batches |
| 429 | too many requests, too many wrong keys, or too much open work: always with `Retry-After` |
| 503 | the bot is starting (`Retry-After: 5`), restarting, or its library file is still loading (`Retry-After: 30`) |

### Limits

* `API_RATE_PER_MINUTE` requests per key (default 60); every answer carries
  `X-RateLimit-Limit` and `X-RateLimit-Remaining`.
* 20 open batches per key, and at most `API_MAX_OPEN_FILES` files waiting for one
  person (default 20,000): every waiting file takes memory.
* Both are live settings (group *API* of `/control` and the *Settings* page): a change
  applies to the next request, and `/api/v1/me` shows the values in use.
* 20 wrong keys from one address in five minutes: that address waits five minutes.
* Right after a start the API answers 503 until the batches saved at the last stop
  run again (with `AUTO_RESUME=false`: until they have been looked at) and the batches
  that ended while the bot was down are settled. So a program asking right after a
  restart sees its batch as it really is, never `paused` for a moment. While the
  library file is still loading (or the bot stops) the answer is 503 too.

## Examples

```bash
KEY=tbk_…    # from the dashboard
curl -sS -X POST https://bot.example.com/api/v1/batches \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"name": "Course notes", "links": ["https://example.com/notes.pdf", "Lecture 1: https://example.com/lecture-1.mp4"]}'
# 202 {"ok": true, "batch": {"id": "3f9c2a7d1b6e4f08", "state": "queued", …}, "problems": [], "duplicates": 0}

curl -sS -H "Authorization: Bearer $KEY" https://bot.example.com/api/v1/batches/3f9c2a7d1b6e4f08
curl -sS -X DELETE -H "Authorization: Bearer $KEY" https://bot.example.com/api/v1/batches/3f9c2a7d1b6e4f08

# a whole batch file, read like one sent to the bot
jq -Rs '{name: "Course notes", text: .}' notes.txt | curl -sS -X POST https://bot.example.com/api/v1/batches \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d @-
```

Python, with [requests](https://pypi.org/project/requests/): send, then follow until
the batch is over, waiting as long as `Retry-After` asks.

```python
import os
import time

import requests

BASE = "https://bot.example.com"
session = requests.Session()
session.headers["Authorization"] = f"Bearer {os.environ['TELEBATCH_KEY']}"


def call(method, path, **kwargs):
    """One request; waits and asks again while the bot says 429 or 503."""
    while True:
        answer = session.request(method, BASE + path, timeout=30, **kwargs)
        if answer.status_code not in (429, 503):
            return answer
        time.sleep(int(answer.headers.get("Retry-After", "5")))


sent = call("POST", "/api/v1/batches", headers={"Idempotency-Key": "notes-2026-12-13"}, json={
    "name": "Course notes",
    "links": ["https://example.com/notes.pdf", {"title": "Lecture 1", "url": "https://example.com/lecture-1.mp4"}],
})
sent.raise_for_status()
batch = sent.json()["batch"]
while batch["state"] in ("queued", "running", "paused"):
    time.sleep(10)
    batch = call("GET", sent.headers["Location"]).json()["batch"]
print(batch["state"], batch["counts"])  # "done" may still include failed files
```

## Browsers (CORS)

Off by default: no `Access-Control-*` headers, so only programs on a server can call
the API. `API_CORS_ORIGINS` lists exact origins (`https://tools.example.com`) whose
pages may call `/api/v1`: their preflight is answered and their answers carry
`Access-Control-Allow-Origin` with that origin. `*` is refused at start-up and
credentials are never allowed. Think twice: a key inside a public web page is a key
for every visitor of that page. It suits a page only you open, such as an internal
tool behind a sign-in.
