"""Share a dashboard page as a link that TeleBatch serves itself.

    POST /api/share {kind, params, expires, links, accent}  → {live, text, expires_at, …}
    GET  /s/<token>        the page (no sign-in)
    GET  /s/<token>.txt    the same as plain text

One builder per page. A builder gathers its data with the usual store calls
and returns a function that assembles (title, html, text); that runs in a
thread, so twenty thousand rows don't hold the event loop. Values go into
sharepage's helpers as plain text and are masked and escaped there.

What never goes in: secrets (masked), cookies and other stored secrets
(never read), user ids (names or roles only), and source links unless the
person sharing asks for them (batch, failures, one failure; never the queue).
Tool output and log lines have their links cut to the host: a link can
carry a key that masking does not know.

Only the SHA-256 of a link's token is stored, so no copy of the database
opens a link, and a link can't be shown again after it was made.
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import ipaddress
import logging
import re
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web

from telebatch.config import SHARE_EXPIRY
from telebatch.core import failkinds
from telebatch.core.batchfile import dump_batch
from telebatch.core.models import Lane, Outcome, State
from telebatch.db.store import ShareLimit, StoreError
from telebatch.utils import clock
from telebatch.utils.masking import hide_links, mask
from telebatch.utils.text import human_size, human_time
from telebatch.web import sharepage as sp
from telebatch.web.api import app_of, body, fail, ok
from telebatch.web.clear import people
from telebatch.web.security import is_https, share_headers

LOG = logging.getLogger("telebatch.web")

TOKEN = re.compile(r"[A-Za-z0-9_-]{16,64}")
SHARE_ID = re.compile(r"[0-9a-f]{64}")
WITH_LINKS = frozenset({"batch", "failures", "failure"})  # the only kinds that may carry source links
MAX_ROWS = {"queue": 5000, "library": 20_000, "batch": 20_000, "failures": 2000, "logs": 3000, "history": 1000}
STAGE_LABEL = {"queued": "Queued", "preparing": "Preparing", "downloading": "Downloading", "processing": "Processing",
               "retrying": "Retrying", "waiting": "Waiting for upload", "uploading": "Uploading"}
OUTCOME = {"uploaded": ("Uploaded", "ok"), "existing": ("Known", "info"), "failed": ("Failed", "bad"),
           "cancelled": ("Cancelled", "warn")}
LEVEL_TONE = {"ERROR": "bad", "CRITICAL": "bad", "WARNING": "warn", "INFO": "info"}


class Nothing(ValueError):
    """There is nothing to share; the message is for people."""


Page = tuple[str, str, str]  # title, html, text


@dataclass
class Share:
    app: Any
    params: dict
    links: bool
    accent: str
    names: dict[int, str]

    def clean(self, text) -> str:
        """Free text (titles, reasons, output): links cut to their host
        unless this share carries links."""
        text = "" if text is None else str(text)
        return text if self.links else hide_links(text)

    def who(self, user_id) -> str:
        try:
            return self.names.get(int(user_id)) or "user"
        except (TypeError, ValueError):
            return "user"

    def text(self, name: str, default: str = "", limit: int = 300) -> str:
        value = self.params.get(name, default)
        return str(value if value is not None else default)[:limit].strip()

    def number(self, name: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self.params.get(name, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(value, high))


# ── small helpers ───────────────────────────────────────────────────
def job_stage(job) -> str:
    """The stage of a running file, for colours and labels. The progress
    engine's own stage when it has one, else derived from the state."""
    named = getattr(job.progress, "stage", "")
    if named in STAGE_LABEL:
        return named
    # The same rules as stageOf() in static/js/core.js: keep them in step.
    phase, p = (job.progress.phase or "").lower(), job.progress
    if job.state is State.READY:
        return "waiting"
    if job.state is State.UPLOADING:
        return "processing" if phase.startswith("splitting") else "retrying" if phase.startswith("waiting") else "uploading"
    if job.state is State.DOWNLOADING:
        if phase.startswith("retrying"):
            return "retrying"
        if phase.startswith("processing"):
            return "processing"
        return "downloading" if phase.startswith("downloading") and (p.done or p.percent) else "preparing"
    return "queued"


def _kind_cell(reason: str, stage: str) -> tuple[str, dict]:
    kind = failkinds.kind(reason, stage)
    return kind, sp.cell(failkinds.label(kind), tone=failkinds.colour(kind))


def _when(ts) -> str:
    return clock.stamp(ts) if ts else "–"


def _parts(parts: list[dict]) -> list[tuple[str, str]]:
    links = [p.get("link") or "" for p in parts or []]
    return [("Open" if len(links) == 1 else f"Part {i}", link) for i, link in enumerate(links, start=1) if link]


# ── builders: one per page ──────────────────────────────────────────
async def build_queue(s: Share) -> Callable[[], Page]:
    runs = list(s.app.scheduler.runs.values())
    run_id = s.text("run_id")
    if run_id:
        runs = [r for r in runs if r.id == run_id]
    if not runs:
        raise Nothing("Nothing is running.")
    # One snapshot, taken without an await in between.
    shot = []
    for run in runs:
        jobs = sorted(list(run.jobs.values()), key=lambda j: j.position)
        shot.append((run.name, dict(run.counts), run.total, run.settled, run.percent, run.eta(),
                     [(j.position, s.clean(j.title), j.lane, job_stage(j), round(j.progress.percent)) for j in
                      jobs[:MAX_ROWS["queue"]]], max(0, len(jobs) - MAX_ROWS["queue"])))
    title = f"Queue · {runs[0].name}" if run_id else "Queue"

    def make() -> Page:
        blocks, lines = [], []
        for name, counts, total, settled, percent, eta, rows, more in shot:
            facts = [("Done", f"{percent:.0f}%", "", f"{settled:,} of {total:,}"),
                     ("Uploaded", counts.get(Outcome.UPLOADED, 0), "ok"), ("Known", counts.get(Outcome.EXISTING, 0), "info"),
                     ("Failed", counts.get(Outcome.FAILED, 0), "bad"), ("Cancelled", counts.get(Outcome.CANCELLED, 0), "warn"),
                     ("Left", total - settled, "vio"), ("Time left", human_time(eta) if eta else "not known yet", "")]
            table = sp.table([("#", "num"), ("File", "text"), ("Kind", "text"), ("Now", "chip"), ("Progress", "num")],
                             ([pos, t, "Document" if lane is Lane.LIGHT else "Media",
                               sp.cell(STAGE_LABEL[stage], tone=stage), sp.cell(f"{pct}%", sort=pct)]
                              for pos, t, lane, stage, pct in rows),
                             search="Search files…", empty="Every file is done.", facet=3, more=more)
            blocks.append(sp.section(s.clean(name), sp.stats(facts) + table))
            lines += [f"{s.clean(name)} — {settled:,} of {total:,} done ({percent:.0f}%)"
                      + (f", about {human_time(eta)} left" if eta else ""),
                      *(f"  {pos}. {t} — {STAGE_LABEL[stage]}" + (f" ({pct}%)" if pct else "") for pos, t, _, stage, pct in rows),
                      *([f"  … and {more:,} more"] if more else []), ""]
        html = sp.page(title, f"{len(shot)} running batch(es)", blocks, accent=s.accent)
        return title, html, sp.text_report(title, lines)
    return make


async def build_library(s: Share) -> Callable[[], Page]:
    store, query, order = s.app.store, s.text("q"), s.text("order", "name")
    rows: list[dict] = []
    while len(rows) < MAX_ROWS["library"]:
        page, total = await store.batches_page(query, len(rows), 100, order)
        rows += page
        if len(page) < 100:
            break
    totals = await store.totals()
    if not rows:
        raise Nothing("No batch matches." if query else "The library is empty.")
    more = max(0, total - len(rows))
    title = "Library"

    def make() -> Page:
        facts = [("Batches", totals["batches"], "vio"), ("Files", totals["items"], "info"), ("Locked", totals["locked"], "warn")]
        table = sp.table([("Batch", "text"), ("Files", "num"), ("Locked", "chip"), ("Note", "text")],
                         ([s.clean(b["name"]), b["items"], sp.cell("Locked" if b["locked"] else "Open",
                                                                    tone="warn" if b["locked"] else ""), s.clean(b["note"])]
                          for b in rows), search="Search batches…", facet=2, more=more)
        sub = f"Batches matching “{query}”" if query else "Every batch in the library"
        html = sp.page(title, sub, [sp.stats(facts), sp.section("Batches", table)], accent=s.accent)
        text = sp.text_report(title, [f"{s.clean(b['name'])} — {b['items']:,} file(s)" + (" · locked" if b["locked"] else "")
                                      for b in rows], [("Batches", f"{totals['batches']:,}"), ("Files", f"{totals['items']:,}")])
        return title, html, text
    return make


async def build_batch(s: Share) -> Callable[[], Page]:
    store, batch_id = s.app.store, s.text("id")
    batch = await store.batch(batch_id) if batch_id else None
    if not batch:
        raise Nothing("That batch does not exist.")
    rows: list[dict] = []
    while len(rows) < MAX_ROWS["batch"]:
        page, total = await store.items_page(batch_id, "", len(rows), 200)
        rows += page
        if len(page) < 200:
            break
    if not rows:
        raise Nothing("That batch is empty.")
    more = max(0, batch["items"] - len(rows))
    name = s.clean(batch["name"])
    title = f"Batch · {name}"

    def make() -> Page:
        columns = [("#", "num"), ("Title", "text"), ("Size", "num"), ("Telegram", "links")]
        if s.links:
            columns.append(("Source", "mono"))
        body = []
        for f in rows:
            row = [f["position"], s.clean(f["title"]), sp.cell(human_size(f["size"]), sort=f["size"]),
                   sp.cell("", href=_parts(f["parts"]))]
            if s.links:
                row.append(sp.cell(f["url"], href=f["url"]))
            body.append(row)
        table = sp.table(columns, body, search="Search titles…", more=more,
                         note="Telegram links open for members of the storage channel only.")
        facts = [("Files", batch["items"], "vio"), ("Size", human_size(sum(f["size"] or 0 for f in rows)), "info"),
                 ("Locked", "Yes" if batch["locked"] else "No", "warn" if batch["locked"] else "")]
        html = sp.page(title, s.clean(batch["note"]), [sp.stats(facts), sp.section("Files", table)], accent=s.accent)
        if s.links:  # a batch file the bot reads again
            text = dump_batch([(f["title"], f["url"]) for f in rows])
        else:
            text = sp.text_report(title, [f"{f['position']}. {s.clean(f['title'])}"
                                          + "".join(f"  {link}" for _, link in _parts(f["parts"])) for f in rows])
        return title, html, text
    return make


async def build_failures(s: Share) -> Callable[[], Page]:
    kind = s.text("kind")
    rows, total = await s.app.store.failures_page(s.text("q"), s.text("reason", limit=500), 0, MAX_ROWS["failures"],
                                                  bool(s.params.get("open")), kind if kind in failkinds.KINDS else "")
    if not rows:
        raise Nothing("No failures to share.")
    title = "Failed files"

    def make() -> Page:
        kinds, reasons, batches = Counter(), Counter(), Counter()
        table, groups = [], {}
        for f in rows:
            k, chip = _kind_cell(f["reason"], f["stage"])
            reason = s.clean(f["reason"] or "failed")
            kinds[k] += 1
            reasons[(reason, k)] += 1
            batches[f["batch_name"]] += 1
            more = [*([f"Link: {f['url']}"] if s.links else []),
                    *([f"Command:\n{s.clean(f['command'])}"] if f["command"] else []),
                    *([f"Output:\n{s.clean(f['detail'])}"] if f["detail"] else [])]
            table.append([sp.cell(f["ts"]), s.clean(f["batch_name"]), s.clean(f["title"]), chip,
                          sp.cell(reason, detail="\n\n".join(more) or None),
                          "retried" if f["resolved"] else (f["stage"] or "download"), s.who(f["user_id"])])
            groups.setdefault(f["batch_name"], []).append(f)
        facts = [("Failed", total, "bad"), ("Not retried", sum(not f["resolved"] for f in rows), "warn"),
                 ("Kinds", len(kinds), "vio"), ("Batches", len(batches), "info"), ("Last", _when(rows[0]["ts"]), "")]
        blocks = [sp.stats(facts),
                  sp.section("By kind", sp.bars([(failkinds.label(k), n, failkinds.colour(k)) for k, n in kinds.items()])),
                  sp.section("By reason", sp.bars([(r, n, failkinds.colour(k)) for (r, k), n in reasons.most_common(12)])),
                  sp.section("Files", sp.table(
                      [("When", "time"), ("Batch", "text"), ("File", "text"), ("Kind", "chip"), ("Reason", "text"),
                       ("Stage", "text"), ("User", "text")], table, search="Search files, batches, reasons…", facet=3,
                      more=max(0, total - len(rows)),
                      note="Source links are included." if s.links else "Source links are left out."))]
        filters = " · ".join(x for x in (s.text("q"), failkinds.label(kind) if kind in failkinds.KINDS else "",
                                         s.text("reason")) if x)
        html = sp.page(title, f"Filtered: {s.clean(filters)}" if filters else "The newest failures", blocks, accent=s.accent)
        lines = []
        for batch, group in groups.items():
            lines.append(f"# {s.clean(batch) or '–'} — {len(group)} failed")
            if s.links:  # each group reads as a batch file: send it to the bot to try again
                lines.append(dump_batch([(f["title"], f["url"]) for f in group]).rstrip("\n"))
            else:
                lines += [f"{s.clean(f['title'])} — {s.clean(f['reason'])}" for f in group]
            lines.append("")
        return title, html, sp.text_report(title, lines, [("Failed", f"{total:,}")])
    return make


async def build_failure(s: Share) -> Callable[[], Page]:
    row = await s.app.store.failure(s.text("id"))
    if not row:
        raise Nothing("That failure is not in the log any more.")
    title = s.clean(row["title"]) or "Failed file"

    def make() -> Page:
        kind = failkinds.kind(row["reason"], row["stage"])
        facts = [("When", _when(row["ts"])), ("Batch", s.clean(row["batch_name"])),
                 ("Stage", row["stage"] or "download"), ("Reason", s.clean(row["reason"])),
                 ("Kind", sp.cell(failkinds.label(kind), tone=failkinds.colour(kind))), ("User", s.who(row["user_id"])),
                 *([("Retried", "yes")] if row["resolved"] else [])]
        blocks = [sp.section("What happened", sp.kv(facts))]
        if s.links:
            blocks.append(sp.section("Link", sp.kv([("Source", sp.cell(row["url"], href=row["url"]))]) + sp.pre(row["url"])))
        if row["command"]:
            blocks.append(sp.section("Command", sp.pre(s.clean(row["command"])), "Secrets are hidden."))
        if row["detail"]:
            blocks.append(sp.section("Output", sp.pre(s.clean(row["detail"]))))
        html = sp.page(title, s.clean(row["batch_name"]), blocks, accent=s.accent)
        report = [*([f"Link:    {row['url']}"] if s.links else []),
                  *(["", "Command:", s.clean(row["command"])] if row["command"] else []),
                  *(["", "Output:", s.clean(row["detail"])] if row["detail"] else [])]
        text = sp.text_report(title, report, [("Batch", s.clean(row["batch_name"])), ("When", _when(row["ts"])),
                                              ("Stage", row["stage"] or "download"), ("Reason", s.clean(row["reason"])),
                                              ("Kind", failkinds.label(kind))])
        return title, html, text
    return make


async def build_logs(s: Share) -> Callable[[], Page]:
    levels = s.params.get("levels")
    wanted = {str(x).upper() for x in levels} if isinstance(levels, list) else {"DEBUG", "INFO", "WARNING", "ERROR"}
    query, limit = s.text("q").lower(), s.number("limit", MAX_ROWS["logs"], 1, MAX_ROWS["logs"])
    entries = [e for e in list(s.app.logs.ring.entries)
               if ("ERROR" if e["level"] == "CRITICAL" else e["level"]) in wanted
               and (not query or query in f"{e['msg']} {e['src']}".lower())][-limit:]
    if not entries:
        raise Nothing("No log line matches.")
    title = "Bot log"

    def make() -> Page:
        # Already masked when written; again now (cheap, and covers older
        # lines), and links are always cut.
        rows = [(e["t"], e["level"], hide_links(e["src"]), hide_links(e["msg"])) for e in entries]
        errors = sum(level in ("ERROR", "CRITICAL") for _, level, _, _ in rows)
        warnings = sum(level == "WARNING" for _, level, _, _ in rows)
        table = sp.table([("Time", "time"), ("Level", "chip"), ("Source", "mono"), ("Message", "mono")],
                         ([sp.cell(t), sp.cell(level, tone=LEVEL_TONE.get(level, "")), src, msg] for t, level, src, msg in rows),
                         search="Filter lines…", facet=1)
        blocks = [sp.stats([("Lines", len(rows), "vio"), ("Errors", errors, "bad"), ("Warnings", warnings, "warn")]),
                  sp.section("Lines", table, f"Secrets and links are hidden. Times are {clock.name()}.")]
        html = sp.page(title, f"The newest {len(rows):,} line(s)", blocks, accent=s.accent)
        text = sp.text_report(title, [f"{clock.fmt(t, '%Y-%m-%d %H:%M:%S')} {level:<7} {src}: {msg}" for t, level, src, msg in rows])
        return title, html, text
    return make


async def build_history(s: Share) -> Callable[[], Page]:
    outcomes = s.params.get("outcomes")
    wanted = {str(o) for o in outcomes} if isinstance(outcomes, list) else set(OUTCOME)
    query, limit = s.text("q").lower(), s.number("limit", 200, 1, MAX_ROWS["history"])
    events = [e for e in await s.app.store.events(limit)
              if e["outcome"] in wanted and (not query or query in f"{e['title']} {e['batch_name']} {e['reason']}".lower())]
    if not events:
        raise Nothing("Nothing in the history matches.")
    title = "History"

    def make() -> Page:
        counts = Counter(e["outcome"] for e in events)
        batches = Counter(s.clean(e["batch_name"]) or "–" for e in events)
        rows = [[sp.cell(e["ts"]), sp.cell(OUTCOME.get(e["outcome"], (e["outcome"], ""))[0],
                                           tone=OUTCOME.get(e["outcome"], ("", ""))[1]),
                 s.clean(e["batch_name"]), s.clean(e["title"]), s.clean(e["reason"]), s.who(e["user_id"])] for e in events]
        blocks = [sp.stats([(label, counts.get(o, 0), tone) for o, (label, tone) in OUTCOME.items()]),
                  sp.section("Batches", sp.bars([(b, n, "vio") for b, n in batches.most_common(15)])),
                  sp.section("Files", sp.table([("When", "time"), ("Outcome", "chip"), ("Batch", "text"), ("File", "text"),
                                                ("Reason", "text"), ("User", "text")], rows, search="Search…", facet=1))]
        html = sp.page(title, f"How the last {len(events):,} file(s) ended", blocks, accent=s.accent)
        text = sp.text_report(title, [f"{_when(e['ts'])}  {OUTCOME.get(e['outcome'], (e['outcome'], ''))[0]:<9} "
                                      f"{s.clean(e['batch_name'])} — {s.clean(e['title'])}"
                                      + (f" — {s.clean(e['reason'])}" if e["reason"] else "") for e in events])
        return title, html, text
    return make


async def build_system(s: Share) -> Callable[[], Page]:
    app = s.app
    info, totals, sync = await asyncio.gather(app.system(), app.store.totals(), app.sync.status())
    st = app.settings
    title = "System"

    def make() -> Page:
        settings = [("Video slots", st.heavy_slots), ("Document slots", st.light_slots), ("Upload slots", st.upload_slots),
                    ("Waiting uploads, at most", st.ready_limit), ("Attempts per file", st.attempts),
                    ("Split above (MB)", st.split_mb), ("Backup every (hours)", st.backup_hours),
                    ("Resume after a restart", "yes" if st.auto_resume else "no"), ("Time zone", f"{clock.name()} · {clock.offset()}")]
        sync_text = ("not used" if not sync["enabled"] else hide_links(sync["error"]) if sync["error"]
                     else f"in step, {sync['pending']:,} change(s) to send")
        machine = [("Memory", f"{info['memory_mb']} MB" + (f" of {info['memory_limit_mb']} MB" if info["memory_limit_mb"] else "")),
                   ("Work folder", f"{human_size(info.get('work_mb', 0) * 1048576)} in {info.get('work_files', 0):,} file(s)"),
                   ("Disk free", f"{info['disk_free_gb']} GB"), ("Up for", human_time(info["uptime"])),
                   ("Database", human_size(info["db_size"])), ("MongoDB", sync_text),
                   ("Sources", ", ".join(src.name for src in app.sources.sources))]
        facts = [("Batches", totals["batches"], "vio"), ("Files", totals["items"], "info"), ("Locked", totals["locked"], "warn")]
        blocks = [sp.stats(facts), sp.section("Machine", sp.kv(machine)), sp.section("Settings", sp.kv(settings))]
        html = sp.page(title, "How the bot is set up and doing", blocks, accent=s.accent)
        return title, html, sp.text_report(title, [], [*machine, *settings])
    return make


BUILDERS: dict[str, Callable[[Share], Awaitable[Callable[[], Page]]]] = {
    "queue": build_queue, "library": build_library, "batch": build_batch, "failures": build_failures,
    "failure": build_failure, "logs": build_logs, "history": build_history, "system": build_system,
}


# ── storing and serving ─────────────────────────────────────────────
def share_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def pack(text: str) -> str:
    return base64.b64encode(gzip.compress(text.encode("utf-8"), 6)).decode("ascii")


def unpack(stored: str) -> str:
    return gzip.decompress(base64.b64decode(stored)).decode("utf-8", "replace")


def _render(make: Callable[[], Page], masker: Callable[[str], str] = mask) -> Page:
    """In a thread: build the page with the one masker (this deployment's
    secrets and the variables' values, utils/masking.py)."""
    with sp.masking(masker):
        title, html, text = make()
    return masker(title)[:200], html, masker(text)


def base_url(request: web.Request, settings) -> tuple[str, bool]:
    """Where the link points, and whether only this machine or network can
    open it (then the dialog says to set PUBLIC_URL)."""
    if settings.public_url:
        base = settings.public_url
    else:
        host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip() if settings.trust_proxy else ""
        host = host or request.host or "localhost"
        if not re.fullmatch(r"[A-Za-z0-9.\-]+(?::\d{1,5})?|\[[0-9A-Fa-f:.]+\](?::\d{1,5})?", host):
            host = "localhost"
        base = f"{'https' if is_https(request, settings.trust_proxy) else 'http'}://{host}"
    try:
        name = (urlsplit(base).hostname or "").lower()
    except ValueError:
        name = ""
    try:
        local = ipaddress.ip_address(name).is_private or ipaddress.ip_address(name).is_loopback
    except ValueError:
        local = name in ("", "localhost") or name.endswith((".localhost", ".local", ".internal", ".lan"))
    return base.rstrip("/"), local


async def create(request: web.Request) -> web.Response:
    app = app_of(request)
    settings = app.settings
    if not settings.share_links:
        return fail("Sharing is off (SHARE_LINKS).", 409)
    data = await body(request)
    kind = str(data.get("kind") or "")
    builder = BUILDERS.get(kind)
    if builder is None:
        return fail("Nothing to share.", 404)
    params = data.get("params") or {}
    if not isinstance(params, dict):
        return fail("Nothing to share.", 400)
    expires = str(data.get("expires") or "")
    if expires not in SHARE_EXPIRY:
        expires = "24h" if kind == "logs" else settings.share_expiry
    accent = str(data.get("accent") or "")
    started = time.monotonic()
    share = Share(app, params, bool(data.get("links")) and kind in WITH_LINKS,
                  accent if accent in sp.ACCENTS else "aurora", await people(app))
    try:
        make = await builder(share)
        title, html, text = await asyncio.to_thread(_render, make, mask)
    except (Nothing, StoreError) as e:
        return fail(str(e), 400)
    except Exception as e:
        # Never a bare 500: the dialog shows this.
        LOG.exception("Sharing %s failed", kind)
        return fail(f"That page could not be made ({type(e).__name__}). The details are in the log.", 500)
    size = len(html.encode("utf-8")) + len(text.encode("utf-8"))
    if size > settings.share_max_mb * 1024 * 1024:
        return fail("That is too much for one page. Narrow it down with the search or filters first.", 413)
    token = secrets.token_urlsafe(18)
    stored_html, stored_text = await asyncio.to_thread(lambda: (pack(html), pack(text)))
    expires_at = time.time() + SHARE_EXPIRY[expires]
    try:
        await app.store.share_put(share_id(token), kind, title, stored_html, stored_text, size, expires_at)
    except ShareLimit as e:
        return fail(str(e), 409)
    base, local = base_url(request, settings)
    # Never the token or the address: whoever reads the log could open it.
    LOG.info("Shared %s (%d KB) in %.1fs, expires in %s", kind, size // 1024, time.monotonic() - started, expires)
    return ok(id=share_id(token), title=title, live=f"{base}/s/{token}", text=f"{base}/s/{token}.txt",
              expires_at=expires_at, expires=expires, local=local)


async def list_shares(request: web.Request) -> web.Response:
    app = app_of(request)
    rows = await app.store.shares_list()
    return ok(on=app.settings.share_links, shares=rows)


async def revoke(request: web.Request) -> web.Response:
    key = request.match_info["id"]
    if not SHARE_ID.fullmatch(key) or not await app_of(request).store.share_revoke(key):
        return fail("That link is not active.", 404)
    LOG.info("A shared link was revoked")
    return ok()


def _message(status: int, title: str, text: str) -> web.Response:
    return web.Response(status=status, text=sp.message_page(title, text), content_type="text/html",
                        headers=share_headers())


async def serve(request: web.Request) -> web.StreamResponse:
    """/s/<token> and /s/<token>.txt, for anyone who has the link."""
    app = app_of(request)
    if not app.ready:
        return _message(503, "Starting", "TeleBatch is starting. Try again in a minute.")
    token, plain = request.match_info["token"], request.path.endswith(".txt")
    row = await app.store.share_get(share_id(token)) if TOKEN.fullmatch(token) else None
    if not row or row["deleted"] or not row["html"]:
        return _message(404, "Not found", "This link does not exist or was revoked.")
    if row["expires_at"] and row["expires_at"] <= time.time():  # never left to the housekeeping
        return _message(410, "Expired", "This link has expired.")
    if plain:
        text = await asyncio.to_thread(unpack, row["text"])
        headers = share_headers()
        if request.query.get("download") == "1":
            name = re.sub(r"[^A-Za-z0-9 ._-]+", "", row["title"]).strip(" .")[:60] or "shared"
            headers["Content-Disposition"] = f'attachment; filename="{name}.txt"'
        return web.Response(text=text, content_type="text/plain", charset="utf-8", headers=headers)
    headers = share_headers(sp.SCRIPT_HASH)
    headers["Vary"] = "Accept-Encoding"
    if "gzip" in request.headers.get("Accept-Encoding", "").lower():
        data = await asyncio.to_thread(base64.b64decode, row["html"])  # stored gzip, sent as it is
        headers.update({"Content-Encoding": "gzip", "Content-Type": "text/html; charset=utf-8"})
        return web.Response(body=data, headers=headers)
    return web.Response(text=await asyncio.to_thread(unpack, row["html"]), content_type="text/html",
                        charset="utf-8", headers=headers)


def register(r: web.UrlDispatcher, settings) -> None:
    r.add_post("/api/share", create)
    r.add_get("/api/shares", list_shares)
    r.add_delete("/api/shares/{id}", revoke)
    if settings.share_links:
        r.add_get("/s/{token:[A-Za-z0-9_-]+}.txt", serve)
        r.add_get("/s/{token:[A-Za-z0-9_-]+}", serve)
