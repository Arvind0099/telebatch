"""Text of the messages. Pure functions, HTML parse mode, always escaped."""
from __future__ import annotations

import time
from collections import Counter
from html import escape

from telebatch.core.batchfile import ParsedBatch, batch_line, header_line
from telebatch.core.models import Job, Outcome, Run, State
from telebatch.utils.text import bar, clip, human_size, human_time

LIMIT = 4000  # Telegram allows 4096

QUALITIES = ("360", "480", "720", "1080", "best", "audio")
QUALITY_LABEL = {"best": "Best", "audio": "Audio only"}


def quality_label(quality: str) -> str:
    return QUALITY_LABEL.get(quality, f"{quality}p")


SHOWN_PROBLEMS = 5   # in the message; more come as a .txt
SHOWN_BATCHES = 8


def title_of(name: str, parsed: ParsedBatch) -> str:
    """What a submission is called: its batch, or "3 batches"."""
    groups = parsed.groups()
    return groups[0][0] if len(groups) == 1 else f"{len(groups)} batches" if groups else name


def problem_line(problem) -> str:
    """'Line 4: no link — “nope”' (plain text)."""
    where = problem.where() if hasattr(problem, "where") else ""
    text = getattr(problem, "text", "")
    reason = getattr(problem, "reason", str(problem))
    return f"{where}: {reason}" + (f" — “{clip(text, 50)}”" if text else "") if where else str(problem)


def preview(name: str, parsed: ParsedBatch, quality: str, force: bool) -> str:
    groups = parsed.groups()
    skipped = f" ({len(parsed.problems)} line(s) skipped)" if parsed.problems else ""
    lines = [f"📄 <b>{escape(clip(title_of(name, parsed), 120))}</b>", "", f"🔗 {len(parsed.items)} link(s){skipped}"]
    if len(groups) > 1:
        lines.append(f"🗂 {len(groups)} batches:")
        lines += [f"   • {escape(clip(batch, 60))} — {len(items)}" for batch, items in groups[:SHOWN_BATCHES]]
        if len(groups) > SHOWN_BATCHES:
            lines.append(f"   … and {len(groups) - SHOWN_BATCHES} more")
    if parsed.shared:
        lines.append(f"♻️ {parsed.shared} link(s) are in more than one batch: downloaded once, added to each")
    if parsed.duplicates:
        lines.append(f"♻️ {parsed.duplicates} repeated link(s) left out")
    if len(groups) == 1:
        for item in parsed.items[:3]:
            lines.append(f"   {item.position}. {escape(clip(item.title, 70))}")
        if len(parsed.items) > 3:
            lines.append(f"   … and {len(parsed.items) - 3} more")
    if parsed.problems:
        lines += ["", f"⚠️ {len(parsed.problems)} line(s) skipped:"]
        lines += [f"   • {escape(clip(problem_line(p), 110))}" for p in parsed.problems[:SHOWN_PROBLEMS]]
        if len(parsed.problems) > SHOWN_PROBLEMS:
            lines.append("   … all of them are in the attached file")
    lines += ["", f"🎞 Quality: <b>{quality_label(quality)}</b>"]
    if force:
        lines.append("🔁 Downloads again even if a file is in the library (see /settings)")
    return "\n".join(lines)


def skipped_text(name: str, problems: list) -> str:
    """Every skipped line of a file, for a .txt document (plain text)."""
    out = [f"Skipped lines of {name}", ""]
    for p in problems:
        where = p.where() if hasattr(p, "where") else ""
        reason = getattr(p, "reason", str(p))
        text = getattr(p, "text", "")
        out.append(f"{where}: {text}" if where and text else where or str(p))
        if where:
            out.append(f"   → {reason}")
    return "\n".join(out) + "\n"


def job_line(job: Job) -> str:
    p = job.progress
    icon = {"upload": "📤"}.get(job.stage, "📥") if job.state is not State.READY else "⏸"
    head = f"{icon} <b>{job.position}.</b> {escape(clip(job.title, 60))}"
    if job.state is State.READY:
        return f"{head}\n      waiting for an upload slot"
    facts = []
    if p.done:
        facts.append(human_size(p.done) + (f" / {human_size(p.total)}" if p.total else ""))
    if p.speed:
        facts.append(f"{human_size(p.speed)}/s")
    if p.eta:
        facts.append(human_time(p.eta))
    detail = " · ".join(facts) or escape(p.phase or "starting")
    return f"{head}\n      {bar(p.percent, 10)} {p.percent:.0f}%  {detail}"


def card(run: Run) -> str:
    """The live status of one batch."""
    c = run.counts
    active = [j for j in run.jobs.values() if j.state in (State.DOWNLOADING, State.UPLOADING)]
    ready = sum(j.state is State.READY for j in run.jobs.values())
    waiting = run.open - len(active) - ready
    head = [f"📦 <b>{escape(clip(run.name, 100))}</b>",
            f"{bar(run.percent, 16)} <b>{run.percent:.0f}%</b>  ({run.settled}/{run.total})", ""]
    tail = ["", f"✅ {c[Outcome.UPLOADED]} uploaded   🗄 {c[Outcome.EXISTING]} known   ❌ {c[Outcome.FAILED]} failed",
            f"⏳ {waiting} waiting" + (f"   ⏸ {ready} ready" if ready else "")]
    tail += held_lines(run)
    if eta := run.eta():
        tail.append(f"🕐 about {human_time(eta)} left")
    body: list[str] = []
    for job in sorted(active, key=lambda j: (j.state is not State.UPLOADING, j.position)):
        line = job_line(job)
        if sum(map(len, head + tail + body)) + len(line) > LIMIT - 200:
            body.append("…")
            break
        body.append(line)
    return "\n".join(head + (body or ["getting started…"]) + tail)


def summary(run: Run) -> str:
    c = run.counts
    title = "🛑 <b>Cancelled</b>" if c[Outcome.CANCELLED] and not c[Outcome.UPLOADED] else "🎉 <b>Done</b>"
    lines = [f"{title} — {escape(clip(run.name, 100))}", "",
             f"📦 {run.total} file(s) in {human_time(max((run.finished or time.time()) - run.started, 0))}",
             f"✅ {c[Outcome.UPLOADED]} uploaded", f"🗄 {c[Outcome.EXISTING]} were in the library",
             f"❌ {c[Outcome.FAILED]} failed"]
    if c[Outcome.CANCELLED]:
        lines.append(f"🛑 {c[Outcome.CANCELLED]} cancelled")
    if run.notes:
        lines.append(f"⚠️ {len(run.notes)} uploaded with pieces left out")
    return "\n".join(lines)


NOTES_SHOWN = 10


def notes_text(run: Run) -> str:
    """Files of a batch that were uploaded with a remark (pieces the server
    no longer had), for a message at the end of the batch."""
    lines = [f"⚠️ <b>Uploaded with pieces left out</b> — {escape(clip(run.name, 80))}", ""]
    for position, title, note in sorted(run.notes)[:NOTES_SHOWN]:
        lines += [f"<b>{position}.</b> {escape(clip(title, 60))}", f"      {escape(clip(note, 250))}"]
    if len(run.notes) > NOTES_SHOWN:
        lines.append(f"… and {len(run.notes) - NOTES_SHOWN} more")
    return "\n".join(lines)


def overview(runs: list[Run], slots: dict, system: str, names: dict[int, str] | None = None) -> str:
    """/status: every batch in a few lines."""
    if not runs:
        return f"😴 Nothing is running.\n\n{system}"
    lines = []
    for run in runs[:12]:
        who = f" · {escape(names[run.user_id])}" if names and run.user_id in names else ""
        active = sum(j.state in (State.DOWNLOADING, State.UPLOADING) for j in run.jobs.values())
        lines += [f"📦 <b>{escape(clip(run.name, 60))}</b>{who}",
                  f"{bar(run.percent)} {run.percent:.0f}%  ({run.settled}/{run.total}, {active} active)", ""]
    if len(runs) > 12:
        lines += [f"… and {len(runs) - 12} more", ""]
    used = "   ".join(f"{label} {slots[k]['busy']}/{slots[k]['limit']}"
                      for k, label in (("heavy", "🎬"), ("light", "📄"), ("upload", "📤")))
    return clip("\n".join([*lines, used, "", system]), LIMIT)


def failure_text(rows: list[dict]) -> str:
    """Failed files as a batch file that can be sent to the bot again: each
    batch under its [[name]], so every line goes back where it came from."""
    out = ["# Failed files. Fix or delete lines and send this file to the bot again.", ""]
    # Lines without a batch first: after a [[header]] they would join it.
    batches = sorted(dict.fromkeys(row.get("batch_name") or "" for row in rows), key=bool)
    for batch in batches:
        if batch:
            out.append(header_line(batch))
        for row in rows:
            if (row.get("batch_name") or "") == batch:
                out.append(f"# {' '.join(str(row['reason']).split())}")
                out.append(batch_line(row["title"], row["url"]))
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


def held_lines(run: Run) -> list[str]:
    """Links that wait because their site refuses this server."""
    held = Counter(job.hints["held"] for job in run.jobs.values() if job.hints.get("held"))
    return [f"🚧 {n} {escape(site_name(key))} link(s) wait: it refuses this server" for key, n in held.items()]


def site_name(key: str) -> str:
    return {"youtube": "YouTube"}.get(key, key)


def hold_notice(site: str, reason: str, minutes: int) -> str:
    """Sent once per user and streak of waits."""
    site, reason = escape(site), escape(reason)
    return (f"⏸ <b>{site} is refusing this server</b> — {reason}. {site} links wait in the queue and try again "
            f"in {minutes} min; the other links go on. Nothing is marked failed. A restart usually gets the "
            f"server another IP address (wait: BLOCK_WAIT_MINUTES).")
