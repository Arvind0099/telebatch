"""The JSON API of the dashboard. Documented in docs/API.md.

Every answer is {"ok": true, …} or {"ok": false, "error": "for people"}.
Lists are paged in SQL; actions call the same functions as the bot commands.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import sqlite3
import time
from html import escape

from aiohttp import web

from telebatch import cookies
from telebatch.bot.views import QUALITIES
from telebatch.core import failkinds
from telebatch.core.apibatches import ApiError
from telebatch.core.batchfile import clean_name, dump_batch, parse_batch
from telebatch.core.live import NOT_SAVED
from telebatch.core.models import Job, Lane, Run, State, stage_of
from telebatch.core.variables import SHARED, NotSaved, VarExists
from telebatch.db.store import StoreError
from telebatch.postprocess import options, pdfmark
from telebatch.storage import thumbs
from telebatch.utils import clock
from telebatch.utils.masking import mask
from telebatch.utils.text import safe_name

LOG = logging.getLogger("telebatch.web")

QUEUE_PREVIEW = 40   # waiting jobs listed per batch; the rest is a number (and /remaining)
CHECK_PROBLEMS = 100  # skipped lines listed by /api/submit/check; the rest is a number
CHECK_BATCHES = 200
MAX_STREAMS = 25
MAX_BULK = 1000


def ok(**data) -> web.Response:
    return web.json_response({"ok": True, **data})


def fail(message: str, status: int = 400) -> web.Response:
    return web.json_response({"ok": False, "error": str(message)}, status=status)


async def body(request: web.Request) -> dict:
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        data = None
    return data if isinstance(data, dict) else {}


def number(request: web.Request, name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(request.query.get(name, default))
    except ValueError:
        value = default
    return max(low, min(value, high))


def app_of(request: web.Request):
    return request["web"].app


# ── the queue ───────────────────────────────────────────────────────
def job_view(job: Job) -> dict:
    p = job.progress
    return {"id": job.id, "position": job.position, "title": job.title, "url": job.url, "state": job.state.value,
            "lane": job.lane.value, "phase": p.phase, "percent": round(p.percent, 1), "speed": round(p.speed),
            "eta": round(p.eta), "done": p.done, "total": p.total,
            "stage": stage_of(job), "part": p.part, "parts": p.parts}


def run_view(run: Run, name: str) -> dict:
    shown: list[Job] = []
    waiting = heavy = 0
    for job in list(run.jobs.values()):
        heavy += job.lane is Lane.HEAVY
        if job.state is State.QUEUED:
            waiting += 1
            if waiting > QUEUE_PREVIEW:
                continue
        shown.append(job)
    order = {State.UPLOADING: 0, State.DOWNLOADING: 1, State.PROCESSING: 1, State.READY: 2, State.QUEUED: 3}
    shown.sort(key=lambda j: (order.get(j.state, 9), j.position))
    left = {"total": run.open, "heavy": heavy, "light": run.open - heavy}
    return {"id": run.id, "name": run.name, "user_id": str(run.user_id), "user": name, "total": run.total,
            "settled": run.settled, "percent": round(run.percent, 1),
            "eta": run.eta_s if left["total"] else 0, "eta_rough": run.eta_rough, "left": left,
            "counts": {o.value: n for o, n in run.counts.items()}, "started": run.started,
            "via": "api" if run.tag else "",
            "waiting": waiting, "hidden": max(0, waiting - QUEUE_PREVIEW), "jobs": [job_view(j) for j in shown]}


def estimate_view(scheduler, runs: list[dict]) -> dict:
    """The time left over everything running (measured every few seconds by
    the scheduler: batches share the slots), with the open files counted now."""
    left = {k: sum(r["left"][k] for r in runs) for k in ("total", "heavy", "light")}
    measured = scheduler.estimate
    eta, rough = measured.get("eta"), measured.get("rough", True)
    if not left["total"]:
        eta, rough = 0, False
    elif not measured.get("open"):  # measured before these files came: not known yet
        eta, rough = None, True
    return {"eta": eta, "rough": rough, "left": left}


async def queue_snapshot(app) -> dict:
    users = await app.access.users()
    scheduler = app.scheduler
    runs = [run_view(r, users.get(str(r.user_id), "")) for r in list(scheduler.runs.values())]
    return {
        "runs": runs, "estimate": estimate_view(scheduler, runs),
        "finished": [{"id": r.id, "name": r.name, "total": r.total, "finished": r.finished, "batch_id": r.batch_id,
                      "counts": {o.value: n for o, n in r.counts.items()}} for r in list(scheduler.finished)[::-1][:8]],
        "slots": scheduler.slots(), "system": await app.system(), "holds": scheduler.holds_view()}


async def status(request: web.Request) -> web.Response:
    return ok(**await queue_snapshot(app_of(request)))


async def stream(request: web.Request) -> web.StreamResponse:
    """Server-sent events: a message whenever the picture changes."""
    app, server = app_of(request), request["web"]
    if len(server.streams) >= MAX_STREAMS:
        return fail("Too many open dashboards.", 503)
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store",
                                           "X-Accel-Buffering": "no"})
    await response.prepare(request)
    me = object()
    server.streams.add(me)
    last, quiet = "", time.monotonic()
    try:
        while not server.closing.is_set():
            data = json.dumps(await queue_snapshot(app), separators=(",", ":"))
            now = time.monotonic()
            if data != last:
                await response.write(f"data: {data}\n\n".encode())
                last, quiet = data, now
            elif now - quiet > 20:  # keeps proxies from closing the line
                await response.write(b": still here\n\n")
                quiet = now
            try:
                async with asyncio.timeout(1.2):
                    await server.closing.wait()
            except TimeoutError:
                pass
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        server.streams.discard(me)
    return response


async def read_limited(request: web.Request, limit: int, message: str) -> bytes:
    """The request body, refused (StoreError) above `limit` bytes. Read here
    and not through aiohttp's client_max_size, which is the same for every
    route; nothing is kept beyond the limit."""
    if (request.content_length or 0) > limit:
        raise StoreError(message)
    received, size = [], 0
    async for chunk in request.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > limit:
            raise StoreError(message)
        received.append(chunk)
    return b"".join(received)


async def _parsed_request(request: web.Request, need_text: bool = True):
    """(parsed, batch name, data) of a New batch request. The same reading
    of a batch file as the bot's: core/batchfile.parse_batch."""
    app = app_of(request)
    megabytes = app.settings.max_batch_file_mb
    too_much = f"That is too much at once: at most {megabytes} MB."
    raw = await read_limited(request, megabytes * 1024 * 1024 * 2 + 64 * 1024, too_much)  # JSON escapes
    # Decoding and reading a few megabytes takes a while: not on the loop.
    return await asyncio.to_thread(_read_request, raw, need_text, megabytes, too_much, app.default_name(),
                                   app.settings.max_batch_items, app.file_key)


def _read_request(raw: bytes, need_text: bool, megabytes: int, too_much: str, default: str, limit: int, key):
    try:
        data = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise StoreError("That request was not JSON.") from None
    data = data if isinstance(data, dict) else {}
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        if need_text:
            raise StoreError("Choose a .txt or .json file, or paste the lines.")
        text = ""
    if len(text.encode("utf-8", "replace")) > megabytes * 1024 * 1024:
        raise StoreError(too_much)
    name = clean_name(str(data.get("name") or "")) or default  # as typed; the dashboard fills it in
    parsed = parse_batch(text, "", limit, name, key, "json" if data.get("kind") == "json" else "")
    if parsed.error:
        raise StoreError(parsed.error)  # a .json file that is none: nothing to show
    return parsed, name, data


def _summary(parsed, name: str) -> dict:
    groups = parsed.groups()
    return {"files": len(parsed.items), "unique": parsed.unique, "shared": parsed.shared,
            "duplicates": parsed.duplicates, "default_name": name, "format": parsed.format,
            "batch_count": len(groups), "batches": [{"name": n, "files": len(items)} for n, items in groups[:CHECK_BATCHES]]}


async def check_submit(request: web.Request) -> web.Response:
    """What /api/submit would queue, without queueing anything."""
    app = app_of(request)
    parsed, name, _ = await _parsed_request(request, need_text=False)
    problems = [{"line": p.line, "where": p.where(), "text": p.text, "reason": p.reason}
                for p in parsed.problems[:CHECK_PROBLEMS]]
    return ok(**_summary(parsed, name), problem_count=len(parsed.problems), problems=problems,
              max_mb=app.settings.max_batch_file_mb, max_items=app.settings.max_batch_items)


async def submit(request: web.Request) -> web.Response:
    app = app_of(request)
    parsed, name, data = await _parsed_request(request)
    if not parsed.items:
        raise StoreError("No links found. Write one per line: Title: https://link")
    quality = str(data.get("quality") or "720")
    if quality not in QUALITIES:
        raise StoreError("Unknown quality.")
    owner = app.settings.owner_ids[0] if app.settings.owner_ids else 0
    runs = await app.scheduler.submit_many(owner, parsed.groups(), quality, bool(data.get("force")))
    if app.client:
        for run in runs:
            await app.announce(run, f"🚀 {run.total} file(s) of <b>{escape(run.name)}</b> queued from the dashboard…")
    return ok(id=runs[0].id, ids=[run.id for run in runs], total=sum(run.total for run in runs),
              problems=[str(p) for p in parsed.problems[:20]], **_summary(parsed, name))


async def cancel_run(request: web.Request) -> web.Response:
    count = await app_of(request).scheduler.cancel_run(request.match_info["id"])
    return ok(cancelled=count) if count else fail("That batch is not running.", 404)


async def cancel_job(request: web.Request) -> web.Response:
    done = await app_of(request).scheduler.cancel_job(request.match_info["id"])
    return ok() if done else fail("That file is not in the queue any more.", 404)


async def remaining(request: web.Request) -> web.Response:
    """Every open file of one running batch, paged. The live status lists
    only the first waiting ones: a 5,000-line queue in every update was the
    most expensive thing a dashboard can do. No links: one can carry a token."""
    run = app_of(request).scheduler.runs.get(request.match_info["id"])
    if not run:
        return fail("That batch is not running any more.", 404)
    offset, limit = number(request, "offset", 0, 0, 10**9), number(request, "limit", 50, 1, 200)
    words, lane = request.query.get("q", "").strip().casefold(), request.query.get("lane", "")
    jobs = list(run.jobs.values())  # in the order of the batch
    counts = {"heavy": sum(j.lane is Lane.HEAVY for j in jobs)}
    counts["light"] = len(jobs) - counts["heavy"]
    if lane in ("heavy", "light"):
        jobs = [j for j in jobs if j.lane.value == lane]
    if words:
        jobs = [j for j in jobs if words in f"{j.position} {j.title} {j.batch_name}".casefold()]
    files = [{"id": j.id, "position": j.position, "title": j.title, "lane": j.lane.value, "quality": j.quality,
              "state": j.state.value, "stage": stage_of(j)} for j in jobs[offset:offset + limit]]
    return ok(id=run.id, name=run.name, files=files, total=len(jobs), offset=offset, limit=limit, counts=counts)


# ── the library ─────────────────────────────────────────────────────
async def batches(request: web.Request) -> web.Response:
    app = app_of(request)
    offset, limit = number(request, "offset", 0, 0, 10**9), number(request, "limit", 30, 1, 100)
    rows, total = await app.store.batches_page(request.query.get("q", "").strip(), offset, limit,
                                               request.query.get("order", "name"))
    return ok(batches=rows, total=total, offset=offset, limit=limit, totals=await app.store.totals())


async def items(request: web.Request) -> web.Response:
    app, batch_id = app_of(request), request.match_info["id"]
    batch = await app.store.batch(batch_id)
    if not batch:
        return fail("That batch does not exist.", 404)
    offset, limit = number(request, "offset", 0, 0, 10**9), number(request, "limit", 50, 1, 200)
    rows, total = await app.store.items_page(batch_id, request.query.get("q", "").strip(), offset, limit)
    return ok(batch=batch, items=rows, total=total, offset=offset, limit=limit)


async def change_batch(request: web.Request) -> web.Response:
    app, batch_id, data = app_of(request), request.match_info["id"], await body(request)
    if not await app.store.batch(batch_id):
        return fail("That batch does not exist.", 404)
    if "name" in data:
        await app.store.rename_batch(batch_id, str(data["name"]))
    await app.store.update_batch(batch_id, locked=bool(data["locked"]) if "locked" in data else None,
                                 note=str(data["note"]) if "note" in data else None)
    return ok(batch=await app.store.batch(batch_id))


async def delete_batch(request: web.Request) -> web.Response:
    return ok(removed=await app_of(request).store.delete_batch(request.match_info["id"]))


async def remove_items(request: web.Request) -> web.Response:
    ids = (await body(request)).get("ids")
    if not isinstance(ids, list) or not ids:
        raise StoreError("Nothing is selected.")
    if len(ids) > MAX_BULK:
        raise StoreError(f"At most {MAX_BULK} at a time.")
    return ok(removed=await app_of(request).store.remove_items(request.match_info["id"], [str(i) for i in ids]))


async def export(request: web.Request) -> web.Response:
    """The batch as a TXT file the bot can read again."""
    app, batch_id = app_of(request), request.match_info["id"]
    batch = await app.store.batch(batch_id)
    if not batch:
        return fail("That batch does not exist.", 404)
    rows, offset = [], 0
    while True:
        page, _ = await app.store.items_page(batch_id, "", offset, 1000)
        rows += [(r["title"], r["url"]) for r in page]
        offset += len(page)
        if len(page) < 1000:
            break
    name = safe_name(batch["name"], limit=80).encode("ascii", "ignore").decode().strip() or "batch"
    return web.Response(text=dump_batch(rows), content_type="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{name}.txt"'})


async def search(request: web.Request) -> web.Response:
    app, text = app_of(request), request.query.get("q", "").strip()
    found, (named, _) = await asyncio.gather(app.store.search(text, 12), app.store.batches_page(text, 0, 6))
    return ok(files=found, batches=named if text else [])


# ── failures and history ────────────────────────────────────────────
async def failures(request: web.Request) -> web.Response:
    app = app_of(request)
    offset, limit = number(request, "offset", 0, 0, 10**9), number(request, "limit", 25, 1, 100)
    kind = request.query.get("kind", "")
    rows, total = await app.store.failures_page(request.query.get("q", "").strip(), request.query.get("reason", ""),
                                                offset, limit, request.query.get("open") == "1",
                                                kind if kind in failkinds.KINDS else "")
    for row in rows:
        row["kind"] = failkinds.kind(row["reason"], row["stage"])
    return ok(failures=rows, total=total, offset=offset, limit=limit, summary=await app.store.failure_summary())


async def clear_failures(request: web.Request) -> web.Response:
    return ok(removed=await app_of(request).store.clear_failures())


async def retry(request: web.Request) -> web.Response:
    app, data = app_of(request), await body(request)
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > MAX_BULK:
        raise StoreError("Nothing is selected.")
    runs = await app.scheduler.retry(ids=[str(i) for i in ids])
    for run in runs:
        await app.announce(run, f"🔁 Retrying {run.total} file(s)…")
    total = sum(run.total for run in runs)
    return ok(queued=total) if total else fail("These were already retried.", 409)


async def history(request: web.Request) -> web.Response:
    return ok(events=await app_of(request).store.events(number(request, "limit", 200, 1, 1000),
                                                        request.query.get("outcome", "")))


# ── logs and system ─────────────────────────────────────────────────
async def logs(request: web.Request) -> web.Response:
    ring = app_of(request).logs.ring
    return ok(entries=ring.since(number(request, "since", 0, 0, 10**12)), last=ring.seq)


async def logs_download(request: web.Request) -> web.Response:
    path = app_of(request).logs.path
    text = await asyncio.to_thread(path.read_text, "utf-8", "replace")
    return web.Response(text=mask(text), content_type="text/plain",
                        headers={"Content-Disposition": 'attachment; filename="telebatch.log"'})


async def system(request: web.Request) -> web.Response:
    app, s = app_of(request), app_of(request).settings
    info, totals, sync, last, users, database, shares = await asyncio.gather(
        app.system(), app.store.totals(), app.sync.status(), app.store.get("backup:last", {}), app.access.users(),
        app.store.library_state(), app.store.shares_count())
    web_settings = app.live.describe(web_only=True)
    return ok(system=info, totals=totals, sync=sync, cache=app.store.cache_stats(), backup=last, clock=clock.describe(),
              database=database,
              share={"on": s.share_links, "active": shares, "expiry": s.share_expiry},
              users=[{"id": uid, "note": note} for uid, note in users.items()],
              api=await app.apibatches.summary(),
              sources=[src.name for src in app.sources.sources], cookies=await app.cookies.describe(),
              tools=cookies.tools(s.js_runtimes),
              # The values in use (live over env), and which were changed live.
              settings={"heavy_slots": s.heavy_slots, "light_slots": s.light_slots, "upload_slots": s.upload_slots,
                        "ready_limit": s.ready_limit, "attempts": s.attempts, "split_mb": s.split_mb,
                        "backup_hours": s.backup_hours, "auto_resume": s.auto_resume, "timezone": clock.name(),
                        "demo": s.demo},
              shown={item["key"]: item["shown"] for item in web_settings},
              changed=[item["key"] for item in web_settings if item["changed"]])


# ── live settings ───────────────────────────────────────────────────
# Only web settings: a web=False one (bot owners only) is unknown here,
# for reading and for changing.
async def get_settings(request: web.Request) -> web.Response:
    return ok(settings=app_of(request).live.describe(web_only=True))


async def update_setting(request: web.Request) -> web.Response:
    """{key, value} or {key, reset: true}. Checked, stored, then applied;
    the answer is the setting as the server now has it."""
    app, data = app_of(request), await body(request)
    live, key = app.live, data.get("key")
    if not live.on_web(key):
        return fail("Unknown setting.", 404)
    reset = data.get("reset") is True
    if not reset and data.get("value") is None:
        return fail("No value given.")
    try:
        if reset:
            await live.reset(key, by="dashboard")
        else:
            await live.set(key, data["value"], by="dashboard")
    except ValueError as e:
        return fail(str(e))
    except Exception:
        LOG.exception("Setting %s could not be saved", key)
        return fail(NOT_SAVED, 503)
    return ok(setting=live.item(key), changed=sum(item["changed"] for item in live.describe(web_only=True)),
              clock=clock.describe())


# ── cookies (counts and dates only: never a name's value) ───────────
async def cookies_get(request: web.Request) -> web.Response:
    return ok(**await app_of(request).cookies.describe())


async def cookies_put(request: web.Request) -> web.Response:
    # JSON escapes tabs and line ends: a 1 MB jar is up to about 3 MB here.
    if (request.content_length or 0) > 3 * cookies.MAX_BYTES:
        return fail(cookies.TOO_BIG, 413)
    try:
        return ok(**await app_of(request).cookies.save((await body(request)).get("text")))
    except cookies.CookieError as e:
        return fail(str(e), e.status)


async def cookies_delete(request: web.Request) -> web.Response:
    jar = app_of(request).cookies
    try:
        removed = await jar.clear()
    except cookies.CookieError as e:
        return fail(str(e), e.status)
    return ok(**await jar.describe()) if removed else fail("No cookies are set.", 404)


async def backup(request: web.Request) -> web.Response:
    """400 with the reason while the library is damaged or a restore is
    pending (`force` overrides only the latter)."""
    link, size = await app_of(request).backup(force=(await body(request)).get("force") is True)
    return ok(link=link, size=size)


async def add_user(request: web.Request) -> web.Response:
    data = await body(request)
    user_id = str(data.get("id") or "").strip()
    if not user_id.isdigit():
        raise StoreError("Give the numeric Telegram id.")
    await app_of(request).access.allow(int(user_id), str(data.get("note") or ""))
    return ok()


async def remove_user(request: web.Request) -> web.Response:
    app, user_id = app_of(request), request.match_info["id"]
    if not user_id.isdigit() or not await app.access.deny(int(user_id)):
        return fail("That user has no access.", 404)
    cancelled = await app.scheduler.cancel_user(int(user_id))
    try:  # their own variables go with the access
        await app.variables.drop_scope(int(user_id))
    except StoreError:
        pass  # logged; without access nobody can use them
    return ok(cancelled=cancelled)


# ── variables (the shared ones; personal ones are set in the bot) ────
async def list_vars(request: web.Request) -> web.Response:
    variables = app_of(request).variables
    return ok(entries=variables.describe(SHARED), loaded=variables.loaded)


async def put_var(request: web.Request) -> web.Response:
    """Write-only: a value goes in, never out. Left out (or empty), the saved
    value stays, which is allowed only while domains and header stay."""
    variables, data = app_of(request).variables, await body(request)
    value = data.get("value")
    try:
        name = await variables.put(SHARED, data.get("name"), value=None if value in (None, "") else value,
                                   hosts=data.get("hosts"), header=data.get("header"), note=data.get("note"),
                                   new=bool(data.get("new")), by="dashboard")
    except VarExists as e:
        return fail(str(e), 409)
    except NotSaved as e:
        return fail(str(e), 503)
    return ok(name=name, entries=variables.describe(SHARED))


async def delete_var(request: web.Request) -> web.Response:
    variables = app_of(request).variables
    try:
        gone = await variables.delete(SHARED, request.match_info["name"], by="dashboard")
    except NotSaved as e:
        return fail(str(e), 503)
    return ok(entries=variables.describe(SHARED)) if gone else fail("That one is already gone.", 404)


# ── API keys and batches from programs (docs/API.md) ────────────────
async def api_keys(request: web.Request) -> web.Response:
    app = app_of(request)
    return ok(keys=await app.apikeys.describe(), users=await app.apikeys.people(),
              enabled=app.settings.api_enabled)


async def make_api_key(request: web.Request) -> web.Response:
    """The only answer that ever contains a key."""
    data = await body(request)
    key, entry = await app_of(request).apikeys.create(str(data.get("name") or ""), data.get("user_id"))
    return ok(key=key, entry=entry)


async def drop_api_key(request: web.Request) -> web.Response:
    return ok() if await app_of(request).apikeys.revoke(request.match_info["id"]) else fail("No such key.", 404)


async def api_batches(request: web.Request) -> web.Response:
    return ok(batches=await app_of(request).apibatches.recent(number(request, "limit", 20, 1, 100)))


async def cancel_api_batch(request: web.Request) -> web.Response:
    batches = app_of(request).apibatches
    try:
        return ok(**await batches.cancel(await batches.find(request.match_info["id"])))
    except ApiError as e:
        return fail(e.message, e.status)


# ── default thumbnails ──────────────────────────────────────────────
def _thumb_kind(request: web.Request) -> str:
    kind = request.match_info["kind"]
    if kind not in thumbs.KINDS:
        raise web.HTTPNotFound(reason="There are thumbnails for videos and for documents only.")
    return kind


async def thumbs_info(request: web.Request) -> web.Response:
    return ok(**await app_of(request).thumbs_info())


async def thumb_picture(request: web.Request) -> web.Response:
    """Straight from the database: the copy on disk may be replaced right now."""
    record = await app_of(request).store.get(thumbs.key(_thumb_kind(request)))
    if not record or not record.get("jpg"):
        return fail("There is none.", 404)
    return web.Response(body=base64.b64decode(record["jpg"]), content_type="image/jpeg",
                        headers={"Cache-Control": "no-cache"})


async def set_thumb(request: web.Request) -> web.Response:
    app, kind = app_of(request), _thumb_kind(request)
    data = await read_limited(request, thumbs.MAX_BYTES, thumbs.TOO_LARGE)
    try:
        return ok(**await app.set_default_thumb(kind, data))
    except sqlite3.Error:
        return fail("The database did not answer. Nothing was changed.", 503)


async def drop_thumb(request: web.Request) -> web.Response:
    app, kind = app_of(request), _thumb_kind(request)
    try:
        if not await app.drop_default_thumb(kind):
            return fail("There is none.", 404)
    except sqlite3.Error:
        return fail("The database did not answer. Nothing was changed.", 503)
    return ok(**await app.thumbs_info())


# ── post-processing: the PDF watermark's card ───────────────────────
def postprocess_view(app) -> dict:
    """The six watermark settings as /api/settings has them, and what the
    card's preview needs."""
    return {"options": options.describe(app.live), "pdf_ready": pdfmark.available(),
            "colors": pdfmark.COLORS, "processors": [p.name for p in app.processors.processors],
            "process_slots": app.settings.process_slots}


async def get_postprocess(request: web.Request) -> web.Response:
    return ok(**postprocess_view(app_of(request)))


async def put_postprocess(request: web.Request) -> web.Response:
    """{key: value, …}; null puts a key back to the environment's value.
    Everything is checked before anything is stored (live settings)."""
    app, data = app_of(request), await body(request)
    if not data:
        return fail("Nothing to change.")
    try:
        checked = options.check(app.live, data)
    except KeyError:
        return fail("Unknown setting.", 404)  # the key is not echoed back
    except ValueError as e:
        return fail(str(e))
    try:
        await options.apply(app.live, checked, by="dashboard")
    except Exception:
        LOG.exception("The watermark settings could not be saved")
        return fail(NOT_SAVED, 503)
    return ok(**postprocess_view(app))


def register(r: web.UrlDispatcher) -> None:
    r.add_get("/api/status", status)
    r.add_get("/api/stream", stream)
    r.add_post("/api/submit", submit)
    r.add_post("/api/submit/check", check_submit)
    r.add_get("/api/thumbs", thumbs_info)
    r.add_get("/api/thumbs/{kind}.jpg", thumb_picture)
    r.add_put("/api/thumbs/{kind}", set_thumb)
    r.add_delete("/api/thumbs/{kind}", drop_thumb)
    r.add_post("/api/runs/{id}/cancel", cancel_run)
    r.add_post("/api/jobs/{id}/cancel", cancel_job)
    r.add_get("/api/batches", batches)
    r.add_patch("/api/batches/{id}", change_batch)
    r.add_delete("/api/batches/{id}", delete_batch)
    r.add_get("/api/batches/{id}/items", items)
    r.add_delete("/api/batches/{id}/items", remove_items)
    r.add_get("/api/batches/{id}/export", export)
    r.add_get("/api/search", search)
    r.add_get("/api/failures", failures)
    r.add_delete("/api/failures", clear_failures)
    r.add_post("/api/failures/retry", retry)
    r.add_get("/api/history", history)
    r.add_get("/api/logs", logs)
    r.add_get("/api/logs/download", logs_download)
    r.add_get("/api/system", system)
    r.add_get("/api/settings", get_settings)
    r.add_patch("/api/settings", update_setting)
    r.add_post("/api/backup", backup)
    r.add_post("/api/users", add_user)
    r.add_delete("/api/users/{id}", remove_user)
    r.add_get("/api/vars", list_vars)
    r.add_put("/api/vars", put_var)
    r.add_delete("/api/vars/{name}", delete_var)
    r.add_get("/api/keys", api_keys)
    r.add_post("/api/keys", make_api_key)
    r.add_delete("/api/keys/{id}", drop_api_key)
    r.add_get("/api/apibatches", api_batches)
    r.add_post("/api/apibatches/{id}/cancel", cancel_api_batch)
    r.add_get("/api/cookies", cookies_get)
    r.add_put("/api/cookies", cookies_put)
    r.add_delete("/api/cookies", cookies_delete)
    r.add_get("/api/runs/{id}/remaining", remaining)
    r.add_get("/api/postprocess", get_postprocess)
    r.add_put("/api/postprocess", put_postprocess)
