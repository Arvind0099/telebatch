# Dashboard API

Every answer is `{"ok": true, …}` or `{"ok": false, "error": "text for people"}`.
Needed: the session cookie from `POST /login` (form fields `user`, `password`) and, for
everything that changes something, the header `X-Requested-With: telebatch`.

| Method | Path | Input | Result |
|---|---|---|---|
| GET | `/health` | no sign-in | `status`: `ok` or `starting`; `database`: `loading`, `ok` or `damaged` (always 200) |
| GET | `/api/status` | | `runs`, `finished`, `slots`, `system` |
| GET | `/api/stream` | | the same as server-sent events, whenever it changes |
| POST | `/api/submit` | `name`, `text`, `quality`, `force` | `id`, `total`, `problems` |
| POST | `/api/runs/{id}/cancel` | | `cancelled` |
| POST | `/api/jobs/{id}/cancel` | | |
| GET | `/api/batches` | `?q=&order=name\|new\|size&offset=&limit=` (≤ 100) | `batches`, `total`, `totals` |
| PATCH | `/api/batches/{id}` | `name`, `note`, `locked`, any of them | `batch` |
| DELETE | `/api/batches/{id}` | | `removed` |
| GET | `/api/batches/{id}/items` | `?q=&offset=&limit=` (≤ 200) | `batch`, `items`, `total` |
| DELETE | `/api/batches/{id}/items` | `ids` (≤ 1000) | `removed` |
| GET | `/api/batches/{id}/export` | | the batch as a TXT file |
| GET | `/api/search` | `?q=` | `files`, `batches` |
| GET | `/api/failures` | `?q=&reason=&open=1&offset=&limit=` | `failures`, `total`, `summary` |
| POST | `/api/failures/retry` | `ids` | `queued` |
| DELETE | `/api/failures` | | `removed` |
| GET | `/api/history` | `?outcome=&limit=` (≤ 1000) | `events` |
| GET | `/api/logs` | `?since=` | `entries`, `last` |
| GET | `/api/logs/download` | | the masked log file |
| GET | `/api/system` | | sync, backup, users, `settings` (values in use), `shown` (as text), `changed` (keys changed live), `clock`, `database` |
| GET | `/api/settings` | | `settings`: the live settings, see below |
| PATCH | `/api/settings` | `key` and `value`, or `key` and `reset: true` | `setting`, `changed` (how many are), `clock` |
| POST | `/api/backup` | `force` (optional) | `link`, `size`; 400 with the reason while the library file is damaged or a restore is pending (`force: true` overrides only the latter) |
| POST | `/api/users` | `id`, `note` | |
| DELETE | `/api/users/{id}` | | `cancelled` (their own variables are deleted too) |
| GET | `/api/vars` | | `entries` (the shared variables, never a value), `loaded` |
| PUT | `/api/vars` | `name`, `value`, `hosts`, `header`, `note`, `new` | `name`, `entries` |
| DELETE | `/api/vars/{name}` | | `entries` |

Times in answers are Unix seconds (UTC). The dashboard formats them in the bot's
`TIMEZONE`, which `/api/system` names in `clock`: `zone`, `label` (`IST`), `offset`
(`UTC+05:30`) and `now`.

`database` in `/api/system`: `state` (`ok` or `damaged`), `reason`, `restore_pending`
(why the last restore did not work, or empty), `last_repair` (`{ts, note}` of the last
repair at start, or null) and `rescued` (uploads kept in the rescue journal since the
start).

Status codes: 400 bad input, 401 sign in, 403 missing header, 404 gone, 409 already
done, 429 too many sign-in attempts, 503 starting (or the library is still loading, or a
setting the database did not save).

Variables are write-only. An entry of `/api/vars` is `name`, `scope`, `declared` (by a
plugin), `set`, `secret`, `label`, `help`, `preview` (`••••` plus the last 4 characters
of values with 16 or more), `length`, `hosts`, `header`, `note`, `updated`. In `PUT`, a
field left out stays as it is; `value` may be left out (or empty) only while `hosts`
(compared as a set) and `header` stay the same. `hosts` is a list or a text with commas
or spaces. `new: true` answers 409 if the name exists; a database that did not answer
gives 503 and changes nothing. See [VARIABLES.md](VARIABLES.md).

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
