"""/api/v1: the batch API for other programs. Documented in docs/API.md.

Its own door, separate from the dashboard's:
* only an API key opens it (Authorization: Bearer … or X-API-Key: …),
  never a key in the address, never the dashboard's session cookie;
* no X-Requested-With: a key in a header is nothing a foreign site can make
  a browser send on its own (that is what the header protects against);
* wrong keys are braked per address, every key has a rate limit;
* CORS only for the exact origins in API_CORS_ORIGINS, never credentials.

The dashboard's /api/* in turn ignores keys.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re

from aiohttp import web

from telebatch.bot.access import Level
from telebatch.bot.views import QUALITIES
from telebatch.core.apibatches import OPEN_PER_KEY, ApiError, iso
from telebatch.core.batchfile import batch_name, parse_batch
from telebatch.db.sqlite import NotReady
from telebatch.utils.masking import mask
from telebatch.web.api import app_of, fail, number, ok
from telebatch.web.security import client_address

LOG = logging.getLogger("telebatch.api")

V1 = "/api/v1"
IN_ADDRESS = {"key", "api_key", "apikey", "token", "access_token"}
_LINK = re.compile(r"https?://\S+", re.I)
MAX_REF = 200
ALLOW_HEADERS = "Authorization, X-API-Key, Content-Type, Idempotency-Key"
EXPOSE_HEADERS = "Location, Retry-After, X-RateLimit-Limit, X-RateLimit-Remaining"
UNAUTHORIZED = "A valid API key is needed: Authorization: Bearer tbk_…"
PARSE_IN_THREAD = 256 * 1024  # bigger bodies are read off the event loop
_HTTP_TEXT = {404: "Not found.", 405: "That method is not allowed here.",
              413: "The request is too large: at most 8 MB."}


def is_v1(path: str) -> bool:
    return path == V1 or path.startswith(V1 + "/")


def _answer(error: ApiError) -> web.Response:
    response = web.json_response({"ok": False, "error": error.message, **error.extra}, status=error.status)
    if error.retry_after:
        response.headers["Retry-After"] = str(error.retry_after)
    return response


def read_key(request: web.Request) -> str:
    scheme, _, value = request.headers.get("Authorization", "").strip().partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return request.headers.get("X-API-Key", "").strip()


# ── the door ────────────────────────────────────────────────────────
async def guard(request: web.Request, handler, app) -> web.StreamResponse:
    """Called by the server's middleware for every /api/v1 path, before the
    dashboard's checks (which would ask for a cookie)."""
    try:
        response = await _checked(request, handler, app)
    except ApiError as e:
        response = _answer(e)
    except NotReady as e:  # the library is loading (or closing): ask again soon
        response = _answer(ApiError(503, str(e), 30))
    except web.HTTPException as e:
        response = fail(_HTTP_TEXT.get(e.status, e.reason), e.status)
        if "Allow" in e.headers:  # 405: which methods would work
            response.headers["Allow"] = e.headers["Allow"]
    except (asyncio.CancelledError, ConnectionResetError):
        raise
    except Exception:
        LOG.exception("%s %s failed", request.method, request.path)  # never the query or the headers
        response = fail("Something went wrong. The details are in the log.", 500)
    if not response.prepared:
        _cors(request, response, app.settings)
        if rate := request.get("api_rate"):
            response.headers["X-RateLimit-Limit"], response.headers["X-RateLimit-Remaining"] = map(str, rate)
    return response


async def _checked(request: web.Request, handler, app) -> web.StreamResponse:
    settings, keys = app.settings, app.apikeys
    if not (settings.dashboard_enabled and settings.api_enabled):
        raise web.HTTPNotFound()
    if request.method == "OPTIONS":  # a browser's preflight never carries a key
        return _preflight(request, settings)
    if IN_ADDRESS & {name.lower() for name in request.query}:
        raise ApiError(400, "Send the key in a header (Authorization: Bearer …), never in the address.")
    address = client_address(request, settings.trust_proxy)
    if keys.brake.blocked(address):
        raise ApiError(429, "Too many wrong keys. Wait five minutes.", 300)
    if not app.ready or not app.resumed.is_set():
        # Until the saved queue was resumed and the API batches that ended
        # while the bot was down were settled (App._open_api).
        stopping = app.resumed.is_set()
        raise ApiError(503, "The bot is restarting…" if stopping else "The bot is starting…", 30 if stopping else 5)
    entry = await keys.check(read_key(request))
    if entry is None:
        keys.brake.failed(address)
        LOG.warning("API request without a valid key from %s", address)
        response = fail(UNAUTHORIZED, 401)
        response.headers["WWW-Authenticate"] = 'Bearer realm="telebatch"'
        return response
    if await keys.level(entry["user_id"]) < Level.USER:
        raise ApiError(403, "The person this key acts for has no access any more.")
    per_minute = settings.api_rate_per_minute
    allowed, left, wait = keys.limiter.take(entry["id"], per_minute)
    request["api_rate"] = (per_minute, left)
    if not allowed:
        raise ApiError(429, f"Too many requests: at most {per_minute} a minute.", wait)
    request["api_key"] = entry
    await keys.seen(entry)
    return await handler(request)


def _origin(request: web.Request, settings) -> str:
    origin = request.headers.get("Origin", "")
    return origin if origin and origin.lower().rstrip("/") in settings.api_cors_origins else ""


def _preflight(request: web.Request, settings) -> web.Response:
    response = web.Response(status=204)
    if _origin(request, settings):
        response.headers.update({"Access-Control-Allow-Methods": "GET, POST, DELETE",
                                 "Access-Control-Allow-Headers": ALLOW_HEADERS, "Access-Control-Max-Age": "600"})
    return response


def _cors(request: web.Request, response: web.StreamResponse, settings) -> None:
    """Off without API_CORS_ORIGINS. Never "*", never credentials."""
    if not settings.api_cors_origins:
        return
    response.headers["Vary"] = "Origin"
    if origin := _origin(request, settings):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Expose-Headers"] = EXPOSE_HEADERS


# ── reading a submission ────────────────────────────────────────────
async def _json(request: web.Request) -> dict:
    raw = await request.read()  # over the server's body limit: 413
    try:
        if len(raw) > PARSE_IN_THREAD:
            data = await asyncio.to_thread(json.loads, raw)
        else:
            data = json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        raise ApiError(400, "Send a JSON object (Content-Type: application/json).")
    return data


def _flag(data: dict, name: str, default: bool) -> bool:
    value = data.get(name)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ApiError(400, f'"{name}" must be true or false.')
    return value


def options(data: dict) -> tuple[str, str, bool, bool, bool]:
    """(name, quality, force, notify, check)."""
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ApiError(400, "Give the batch a name.")
    quality = data.get("quality", data.get("resolution"))
    if quality is None:
        quality = "720"  # fixed, so programs get the same result whoever they act for
    if isinstance(quality, int) and not isinstance(quality, bool):
        quality = str(quality)
    quality = quality.strip().lower() if isinstance(quality, str) else ""
    if quality.endswith("p") and quality[:-1].isdigit():
        quality = quality[:-1]
    if quality not in QUALITIES:
        raise ApiError(400, f"quality must be one of {', '.join(QUALITIES)}.")
    return (batch_name(name), quality, _flag(data, "force", False), _flag(data, "notify", True),
            _flag(data, "check", False))


def source(data: dict, settings) -> tuple[str, str]:
    """(text, file name) for parse_batch, the reader of Telegram and the
    dashboard too. A list of links becomes JSON entries, never "title: url"
    lines: a title with "http" in it would be taken for the link."""
    text, links = data.get("text"), data.get("links")
    if (text is None) == (links is None):
        raise ApiError(400, 'Send one of "text" (a batch file) or "links" (a list).')
    if text is not None:
        if not isinstance(text, str):
            raise ApiError(400, '"text" must be a string: the batch file.')
        if len(text.encode("utf-8", "replace")) > settings.max_batch_file_mb * 1024 * 1024:
            raise ApiError(413, f"That is too much at once: at most {settings.max_batch_file_mb} MB.")
        kind = data.get("format")
        if kind not in (None, "txt", "json"):
            raise ApiError(400, '"format" must be "txt" or "json".')
        return text, f"batch.{kind}" if kind else ""
    limit = settings.max_batch_items
    if not isinstance(links, list) or not 1 <= len(links) <= limit:
        raise ApiError(400, f'"links" must be a list of 1 to {limit:,} links.')
    entries = []
    for number_, entry in enumerate(links, start=1):
        if isinstance(entry, str):  # "Title: https://…" or just the link, like a line of a TXT file
            found = _LINK.search(entry)
            entries.append({"title": entry[:found.start()] if found else "",
                            "url": found.group() if found else entry.strip()})
            continue
        url = entry.get("url", entry.get("link")) if isinstance(entry, dict) else None
        if not isinstance(url, str):
            raise ApiError(400, f'links, entry {number_}: give a "url".')
        title = entry.get("title", entry.get("name")) or ""
        if not isinstance(title, str):
            raise ApiError(400, f'links, entry {number_}: "title" must be text.')
        entries.append({"title": title, "url": url})
    return json.dumps(entries), "links.json"


def idempotency(request: web.Request) -> str:
    """The Idempotency-Key header, stored as a digest (it is the caller's
    text, and it only has to be compared)."""
    ref = request.headers.get("Idempotency-Key", "").strip()
    if not ref:
        return ""
    if len(ref) > MAX_REF or not (ref.isascii() and ref.isprintable()):
        raise ApiError(400, f"Idempotency-Key: at most {MAX_REF} plain characters.")
    return hashlib.sha256(ref.encode()).hexdigest()[:32]


# ── handlers (request["api_key"] is the checked key) ────────────────
async def me(request: web.Request) -> web.Response:
    app, key = app_of(request), request["api_key"]
    s, level = app.settings, await app.apikeys.level(key["user_id"])
    return ok(key={"id": key["id"], "name": key["name"], "hint": key["hint"], "created": iso(key["created_at"]),
                   "last_used": iso(key["last_used_at"]), "created_at": key["created_at"],
                   "last_used_at": key["last_used_at"] or None},
              acts_as={Level.OWNER: "owner", Level.SUDO: "sudo"}.get(level, "user"),
              limits={"per_minute": s.api_rate_per_minute, "max_open_files": s.api_max_open_files,
                      "max_open_batches": OPEN_PER_KEY, "max_items": s.max_batch_items,
                      "max_text_mb": s.max_batch_file_mb, "qualities": list(QUALITIES)},
              open={"batches": await app.api_tables.open_count(key["id"]),
                    "files": app.apibatches.open_files(key["user_id"])})


async def submit(request: web.Request) -> web.Response:
    app, key = app_of(request), request["api_key"]
    batches, settings = app.apibatches, app.settings
    data = await _json(request)
    name, quality, force, notify, check = options(data)
    ref = idempotency(request)
    if ref and not check and (earlier := await batches.replay(key, ref)):
        return _created(batches, earlier, made=False)
    text, filename = source(data, settings)
    parsed = await asyncio.to_thread(parse_batch, text, filename, settings.max_batch_items, name, app.file_key)
    problems = [mask(p) for p in parsed.problems[:20]]
    if not parsed.items:
        raise ApiError(422, "No usable link: nothing to download.", problems=problems, duplicates=parsed.duplicates)
    if len(groups := parsed.groups()) > 1:
        # One request is one API batch (one row, one tag, one count); each
        # batch of a file numbers its files from 1, so they can't be mixed.
        raise ApiError(422, f"This text holds {len(groups)} batches ([[name]] lines or \"batch\" entries). "
                            "Send one request per batch.", batches=[n for n, _ in groups[:20]])
    if check:
        return ok(checked=True, name=name, quality=quality, total=len(parsed.items), duplicates=parsed.duplicates,
                  problems=problems)
    row, made = await batches.submit(key, name, parsed.items, quality, force, notify, ref)
    return _created(batches, row, made, problems, parsed.duplicates)


def _created(batches, row: dict, made: bool, problems: list[str] | None = None, duplicates: int = 0) -> web.Response:
    data = {"ok": True, "batch": batches.view(row), "problems": problems or [], "duplicates": duplicates}
    if not made:
        data["replayed"] = True  # the same Idempotency-Key: the first answer's batch
    response = web.json_response(data, status=202 if made else 200)
    response.headers["Location"] = f"{V1}/batches/{row['id']}"
    return response


async def list_batches(request: web.Request) -> web.Response:
    app, key = app_of(request), request["api_key"]
    state = request.query.get("state", "all")
    if state not in ("open", "finished", "all"):
        raise ApiError(400, 'state must be "open", "finished" or "all".')
    offset, limit = number(request, "offset", 0, 0, 10**9), number(request, "limit", 20, 1, 100)
    rows, total = await app.api_tables.page(key["id"], state, offset, limit)
    return ok(batches=[app.apibatches.view(r) for r in rows], total=total, offset=offset, limit=limit)


async def get_batch(request: web.Request) -> web.Response:
    app = app_of(request)
    row = await app.apibatches.find(request.match_info["id"], request["api_key"]["id"])
    return ok(batch=app.apibatches.view(row))


async def drop_batch(request: web.Request) -> web.Response:
    app = app_of(request)
    row = await app.apibatches.find(request.match_info["id"], request["api_key"]["id"])
    return ok(**await app.apibatches.cancel(row))


async def files(request: web.Request) -> web.Response:
    """What is stored: the files of the library batch the submission went
    into (which may also hold files sent earlier under the same name),
    with their Telegram links. Never the source links."""
    app = app_of(request)
    row = await app.apibatches.find(request.match_info["id"], request["api_key"]["id"])
    offset, limit = number(request, "offset", 0, 0, 10**9), number(request, "limit", 50, 1, 200)
    found, total = await app.store.items_page(row["batch_id"], "", offset, limit) if row["batch_id"] else ([], 0)
    out = [{"position": f["position"], "title": f["title"], "kind": f["kind"], "quality": f["quality"],
            "size": f["size"], "created": iso(f["created_at"]), "created_at": f["created_at"],
            "parts": [{"link": p.get("link", ""), "chat_id": p.get("chat_id", 0), "message_id": p.get("message_id", 0),
                       "size": p.get("size", 0)} for p in f["parts"]]} for f in found]
    return ok(batch=row["id"], library_batch_id=row["batch_id"], files=out, total=total, offset=offset, limit=limit)


def register(r: web.UrlDispatcher) -> None:
    r.add_get(f"{V1}/me", me)
    r.add_get(f"{V1}/batches", list_batches)
    r.add_post(f"{V1}/batches", submit)
    r.add_get(f"{V1}/batches/{{id}}", get_batch)
    r.add_delete(f"{V1}/batches/{{id}}", drop_batch)
    r.add_get(f"{V1}/batches/{{id}}/files", files)
