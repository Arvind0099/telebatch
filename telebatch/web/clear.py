"""Clear the queue, the failure log, the history or the bot log: for one
user or for everyone.

    GET  /api/clear?what=queue|failures|history|logs  → {total, users: [{user_id, name, count}]}
    POST /api/clear {what, user_id | null}             → {removed}

The queue is cleared the way /cancel does it (cancelled files are recorded
as cancelled), plus what an earlier run left for /resume (queue rows of other
boots, `queue.owner`; a resume that is starting has claimed its rows). Those
are recorded as cancelled too, and an API batch they belonged to is over. Failures are
deleted (the outbox tells MongoDB); that also empties the user's /retry.
The log can only be cleared for everyone: its lines rarely name a user.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import Counter

from aiohttp import web

from telebatch.web.api import app_of, body, fail, ok

LOG = logging.getLogger("telebatch.web")

WHAT = {"queue": "the queue", "failures": "the failure log", "history": "the history", "logs": "the log"}


async def people(app) -> dict[int, str]:
    """Names to show for users: their note, or their role. Never fetched
    from Telegram."""
    names: dict[int, str] = {}
    for key, note in (await app.access.users()).items():
        if str(key).isdigit() and note:
            names[int(key)] = str(note)
    for user_id in app.settings.sudo_ids:
        names.setdefault(user_id, "sudo user")
    for user_id in app.settings.owner_ids:
        names[user_id] = "owner"
    return names


def _live(app) -> tuple[Counter, set[str]]:
    """Open files of the running batches, per user, and their ids."""
    counts, ids = Counter(), set()
    for run in list(app.scheduler.runs.values()):
        jobs = list(run.jobs)
        counts[run.user_id] += len(jobs)
        ids.update(jobs)
    return counts, ids


async def counts(request: web.Request) -> web.Response:
    app, what = app_of(request), request.query.get("what", "")
    if what not in WHAT:
        return fail("Clear what?", 400)
    if what == "logs":
        size = await asyncio.to_thread(app.logs.size)
        return ok(what=what, total=size, unit="bytes", users=[])
    if what == "queue":
        per_user, live = _live(app)
        for row_id, user_id in await app.store.queue_saved():
            if row_id not in live:  # left by an earlier run, waiting for /resume
                per_user[user_id] += 1
    else:
        per_user = Counter(await app.store.counts_by_user("failures" if what == "failures" else "events"))
    names = await people(app)
    users = [{"user_id": str(uid), "name": names.get(uid) or f"user {uid}", "count": n}
             for uid, n in sorted(per_user.items(), key=lambda x: -x[1]) if n]
    return ok(what=what, total=sum(per_user.values()), unit="files", users=users)


async def clear(request: web.Request) -> web.Response:
    app, data = app_of(request), await body(request)
    what = str(data.get("what") or "")
    if what not in WHAT:
        return fail("Clear what?", 400)
    raw = data.get("user_id")
    if raw is None or str(raw).lower() in ("", "all"):
        user_id = None
    elif str(raw).isdigit():
        user_id = int(raw)
    else:
        return fail("Which user?", 400)
    if not app.ready:  # while stopping nothing is settled: the saved queue is what the next start continues
        return fail("The bot is restarting; try again in a minute.", 503)
    try:
        if what == "logs":
            if user_id is not None:
                return fail("The log can only be cleared for everyone.", 400)
            removed = await asyncio.to_thread(app.logs.clear)
        elif what == "queue":
            scheduler = app.scheduler
            if user_id is None:
                removed = 0
                for run in list(scheduler.runs.values()):
                    removed += await scheduler.cancel_run(run.id)
            else:
                removed = await scheduler.cancel_user(user_id)
            _, live = _live(app)
            dropped, tags = await app.store.queue_drop_saved(user_id, live)
            removed += dropped
            if tags and app.apibatches:  # their programs see them cancelled, not paused for ever
                await app.apibatches.settle(tags)
        elif what == "failures":
            removed = await app.store.clear_failures(user_id)
        else:
            removed = await app.store.clear_events(user_id)
    except sqlite3.Error:
        LOG.exception("Clearing %s failed", what)
        return fail("That did not work, the database did not answer.", 503)
    who = "everyone" if user_id is None else (await people(app)).get(user_id) or f"user {user_id}"
    LOG.info("Dashboard cleared %s of %s: %d", WHAT[what], who, removed)
    return ok(removed=removed, who=who)


def register(r: web.UrlDispatcher) -> None:
    r.add_get("/api/clear", counts)
    r.add_post("/api/clear", clear)
