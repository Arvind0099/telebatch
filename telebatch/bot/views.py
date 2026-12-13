"""Text of the messages. Pure functions, HTML parse mode, always escaped."""
from __future__ import annotations

import time
from html import escape

from telebatch.core.batchfile import ParsedBatch
from telebatch.core.models import Job, Outcome, Run, State
from telebatch.utils.text import bar, clip, human_size, human_time

LIMIT = 4000  # Telegram allows 4096

QUALITIES = ("360", "480", "720", "1080", "best", "audio")
QUALITY_LABEL = {"best": "Best", "audio": "Audio only"}


def quality_label(quality: str) -> str:
    return QUALITY_LABEL.get(quality, f"{quality}p")


def preview(name: str, parsed: ParsedBatch, quality: str, force: bool) -> str:
    lines = [f"📄 <b>{escape(clip(name, 120))}</b>", "", f"🔗 {len(parsed.items)} link(s)"]
    if parsed.duplicates:
        lines.append(f"♻️ {parsed.duplicates} repeated link(s) left out")
    for item in parsed.items[:3]:
        lines.append(f"   {item.position}. {escape(clip(item.title, 70))}")
    if len(parsed.items) > 3:
        lines.append(f"   … and {len(parsed.items) - 3} more")
    if parsed.problems:
        lines += ["", f"⚠️ {len(parsed.problems)} line(s) skipped:"]
        lines += [f"   • {escape(clip(p, 90))}" for p in parsed.problems[:5]]
    lines += ["", f"🎞 Quality: <b>{quality_label(quality)}</b>"]
    if force:
        lines.append("🔁 Downloads again even if a file is in the library (see /settings)")
    return "\n".join(lines)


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
    """Failed files as a batch file that can be sent to the bot again."""
    out = ["# Failed files. Fix or delete lines and send this file to the bot again.", ""]
    for row in rows:
        out.append(f"# {row['reason']}")
        out.append(f"{row['title']}: {row['url']}")
    return "\n".join(out) + "\n"
