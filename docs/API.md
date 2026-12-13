# Dashboard API

Every answer is `{"ok": true, …}` or `{"ok": false, "error": "text for people"}`.
Needed: the session cookie from `POST /login` (form fields `user`, `password`) and, for
everything that changes something, the header `X-Requested-With: telebatch`.

| Method | Path | Input | Result |
|---|---|---|---|
| GET | `/health` | no sign-in | `status`: `ok` or `starting` |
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
| GET | `/api/system` | | sync, backup, users, settings, `clock` |
| POST | `/api/backup` | | `link`, `size` |
| POST | `/api/users` | `id`, `note` | |
| DELETE | `/api/users/{id}` | | `cancelled` |

Times in answers are Unix seconds (UTC). The dashboard formats them in the bot's
`TIMEZONE`, which `/api/system` names in `clock`: `zone`, `label` (`IST`), `offset`
(`UTC+05:30`) and `now`.

Status codes: 400 bad input, 401 sign in, 403 missing header, 404 gone, 409 already
done, 429 too many sign-in attempts, 503 starting.
