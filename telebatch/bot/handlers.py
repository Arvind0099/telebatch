"""All commands and buttons."""
from __future__ import annotations

import asyncio
import base64
import logging
import re
import secrets
import time
from dataclasses import dataclass
from html import escape
from io import BytesIO
from pathlib import Path

from telebatch import cookies as cookie_jar
from telebatch.bot import views
from telebatch.bot.access import Level
from telebatch.bot.router import button, command, help_text, keyboard, no_access, send_long, text_file
from telebatch.core.batchfile import ParsedBatch, batch_name, parse_batch
from telebatch.core.live import NOT_SAVED
from telebatch.core.variables import SHARED, VarError, clean_hosts, clean_name
from telebatch.db.store import StoreError
from telebatch.postprocess import options, pdfmark
from telebatch.storage import thumbs
from telebatch.storage.telegram import flood_seconds
from telebatch.utils import clock, proc
from telebatch.utils.system import restart_text
from telebatch.utils.text import clip, human_size, human_time

LOG = logging.getLogger("telebatch.bot")

PAGE = 8
ITEMS_PAGE = 20


# ── a batch arrives ─────────────────────────────────────────────────
@dataclass
class Pending:
    user_id: int
    name: str
    parsed: ParsedBatch
    quality: str
    force: bool


async def on_document(app, message) -> None:
    user_id = message.from_user.id
    if await app.access.level(user_id) < Level.USER:
        await message.reply_text(no_access(user_id))
        return
    document = message.document
    name = document.file_name or ""
    if not name.lower().endswith((".txt", ".json")):
        await message.reply_text("Send a <b>.txt</b> or <b>.json</b> batch file.")
        return
    limit = app.settings.max_batch_file_mb
    if (document.file_size or 0) > limit * 1024 * 1024:
        await message.reply_text(f"The file is too big (limit {limit} MB).")
        return
    data = await message.download(in_memory=True)
    raw = bytes(data.getbuffer())
    default = batch_name(message.caption or name)  # for lines without a [[batch]] of their own
    parsed = await asyncio.to_thread(parse_batch, raw, name, app.settings.max_batch_items, default, app.file_key)
    await _offer(app, message, default, parsed)


async def on_links(app, message) -> None:
    """A text message with links in it."""
    user_id = message.from_user.id
    if await app.access.level(user_id) < Level.USER:
        await message.reply_text(no_access(user_id))
        return
    parsed = parse_batch(message.text or "", limit=app.settings.max_batch_items, default=app.default_name(),
                         key=app.file_key)
    parsed.problems.clear()  # chat text around the links is not an error
    if not parsed.items:
        await message.reply_text(help_text(await app.access.level(user_id)))
        return
    await _offer(app, message, app.default_name(), parsed)


async def _offer(app, message, name: str, parsed: ParsedBatch) -> None:
    if not parsed.items:
        text = "\n".join(f"• {escape(views.problem_line(p))}" for p in parsed.problems[:views.SHOWN_PROBLEMS])
        await message.reply_text(f"⚠️ No links found in that file.\n\n{text}".strip())
        await _send_skipped(message, name, parsed)
        return
    options = await app.user_options(message.from_user.id)
    pending = Pending(message.from_user.id, views.title_of(batch_name(name), parsed), parsed,
                      options["quality"], options["force"])
    token = secrets.token_hex(6)
    app.pending.put(token, pending)
    await message.reply_text(views.preview(pending.name, parsed, pending.quality, pending.force),
                             reply_markup=_offer_buttons(token, pending))
    await _send_skipped(message, name, parsed)


async def _send_skipped(message, name: str, parsed: ParsedBatch) -> None:
    """More skipped lines than the message shows: all of them, as a file."""
    if len(parsed.problems) > views.SHOWN_PROBLEMS:
        await message.reply_document(text_file(views.skipped_text(name, parsed.problems), f"Skipped lines of {name}"))


def _offer_buttons(token: str, pending: Pending):
    picks = [(("● " if q == pending.quality else "") + views.quality_label(q), f"new:{token}:{q}")
             for q in views.QUALITIES]
    return keyboard([picks[:3], picks[3:], [("🚀 Start", f"new:{token}:go"), ("✖️ Discard", f"new:{token}:no")]])


@button("new")
async def new_button(app, query, args) -> None:
    token, action = args[0], args[1]
    pending = app.pending.get(token)
    if not pending or pending.user_id != query.from_user.id:
        await query.answer("This offer has expired. Send the file again.", show_alert=True)
        return
    if action == "no":
        app.pending.pop(token)
        await query.message.edit_text("Discarded.")
    elif action == "go":
        app.pending.pop(token)  # a double tap finds nothing
        await query.answer("Starting…")
        await app.save_user_options(pending.user_id, quality=pending.quality)
        runs = await app.scheduler.submit_many(pending.user_id, pending.parsed.groups(), pending.quality,
                                               pending.force)
        if len(runs) == 1:
            await query.message.edit_text(f"🚀 <b>{escape(pending.name)}</b>\n\n{runs[0].total} file(s) queued…")
            await app.reporter.attach(runs[0], query.message)
            return
        shared = pending.parsed.shared
        note = f" ({shared} repeated link(s): downloaded once, added to each batch)" if shared else ""
        await query.message.edit_text(f"🚀 {sum(r.total for r in runs)} file(s) in {len(runs)} batches queued…{note}")
        for run in runs:  # one live card per batch
            await app.announce(run, f"📦 <b>{escape(run.name)}</b>: {run.total} file(s) queued…")
    elif action in views.QUALITIES:
        pending.quality = action
        await query.message.edit_text(views.preview(pending.name, pending.parsed, pending.quality, pending.force),
                                      reply_markup=_offer_buttons(token, pending))
        await query.answer()


# ── everyday ────────────────────────────────────────────────────────
@command("start", "Start", Level.NOBODY)
async def start(app, message, args) -> None:
    level = await app.access.level(message.from_user.id)
    if level is Level.NOBODY:
        await message.reply_text(no_access(message.from_user.id))
        return
    text = f"👋 Hi <b>{escape(message.from_user.first_name or '')}</b>!\n\n{help_text(level)}"
    url = app.settings.public_url
    if not (url.startswith(("https://", "http://")) and app.settings.dashboard_enabled):
        await message.reply_text(text)
        return
    try:
        await message.reply_text(text, reply_markup=keyboard([[("📊 Dashboard", url)]]))
    except Exception as e:  # noqa: BLE001 - Pyrogram's error classes are not imported here
        if type(e).__name__ != "ButtonUrlInvalid" and "BUTTON_URL_INVALID" not in str(e):
            raise
        # PUBLIC_URL is no address Telegram accepts as a button (localhost, an IP): help without it
        LOG.warning("Telegram refused PUBLIC_URL as a button; /start goes without it")
        await message.reply_text(text)


@command("help", "What I can do", Level.USER)
async def help_command(app, message, args) -> None:
    await message.reply_text(help_text(await app.access.level(message.from_user.id)))


@command("status", "What is running", Level.USER)
async def status(app, message, args) -> None:
    text, markup = await _status(app, message.from_user.id)
    await message.reply_text(text, reply_markup=markup)


async def _status(app, user_id: int):
    sudo = await app.access.level(user_id) >= Level.SUDO
    runs = list(app.scheduler.runs.values()) if sudo else app.scheduler.runs_of(user_id)
    system = await app.system()
    memory = f"🧠 {system['memory_mb']} MB" + (f" of {system['memory_limit_mb']}" if system["memory_limit_mb"] else "")
    line = f"{memory}   💾 {system['disk_free_gb']} GB free   ⏱ {human_time(system['uptime'])}"
    return (views.overview(runs, app.scheduler.slots(), line, await app.access.users() if sudo else None),
            keyboard([[("🔄 Refresh", "status:")]]))


@button("status")
async def status_button(app, query, args) -> None:
    text, markup = await _status(app, query.from_user.id)
    await query.answer()
    await query.message.edit_text(text, reply_markup=markup)


@command("cancel", "Stop your batches, or one file by its number", Level.USER, "[number]")
async def cancel(app, message, args) -> None:
    user_id = message.from_user.id
    runs = app.scheduler.runs_of(user_id)
    if not runs:
        await message.reply_text("Nothing of yours is running.")
        return
    if args.isdigit():
        jobs = [j for run in runs for j in run.jobs.values() if j.position == int(args)]
        if len(jobs) > 1:  # every batch counts from 1: which one is meant?
            rows = [[(f"🛑 #{args} in {clip(j.batch_name, 40)}", f"cjob:{j.id}")] for j in jobs[:10]]
            await message.reply_text(f"File {args} is in {len(jobs)} of your batches. Which one?",
                                     reply_markup=keyboard(rows))
            return
        done = bool(jobs) and await app.scheduler.cancel_job(jobs[0].id)
        await message.reply_text(f"🛑 File {args} cancelled." if done else f"File {args} is not in your queue.")
        return
    if len(runs) == 1:
        count = await app.scheduler.cancel_run(runs[0].id)
        await message.reply_text(f"🛑 Cancelled, {count} file(s) stopped.")
        return
    rows = [[(f"🛑 {clip(r.name, 40)}", f"cancel:{r.id}")] for r in runs[:10]]
    await message.reply_text("Which one?", reply_markup=keyboard([*rows, [("🛑 All of them", "cancel:all")]]))


@button("cancel")
async def cancel_button(app, query, args) -> None:
    user_id = query.from_user.id
    if args[0] == "all":
        count = await app.scheduler.cancel_user(user_id)
        await query.answer(f"{count} file(s) stopped")
        await query.message.edit_text(f"🛑 {count} file(s) stopped.")
        return
    run = app.scheduler.runs.get(args[0])
    if not run:
        await query.answer("That batch is over already.", show_alert=True)
        return
    if run.user_id != user_id and await app.access.level(user_id) < Level.SUDO:
        await query.answer("That is not your batch.", show_alert=True)
        return
    if len(args) < 2:  # one tap must not throw away hours of work
        await query.answer()
        await query.message.edit_reply_markup(keyboard([[("Yes, stop it", f"cancel:{run.id}:yes"),
                                                         ("No", f"keep:{run.id}")]]))
        return
    await query.answer("Stopping…")
    await app.scheduler.cancel_run(run.id)


@button("cjob")
async def cancel_job_button(app, query, args) -> None:
    """One file of one batch, picked after /cancel <number>."""
    user_id = query.from_user.id
    job = next((run.jobs[args[0]] for run in app.scheduler.runs.values() if args and args[0] in run.jobs), None)
    if not job:
        await query.answer("That file is over already.", show_alert=True)
        return
    if job.user_id != user_id and await app.access.level(user_id) < Level.SUDO:
        await query.answer("That is not your file.", show_alert=True)
        return
    done = await app.scheduler.cancel_job(job.id)
    await query.answer("Cancelled" if done else "It is over already")
    await query.message.edit_text(f"🛑 File {job.position} of <b>{escape(clip(job.batch_name, 60))}</b> cancelled."
                                  if done else "That file is over already.")


@button("keep")
async def keep_button(app, query, args) -> None:
    await query.answer("It goes on")
    await query.message.edit_reply_markup(keyboard([[("🛑 Cancel", f"cancel:{args[0]}")]]))


@command("retry", "Try your failed files again", Level.USER)
async def retry(app, message, args) -> None:
    runs = await app.scheduler.retry(user_id=message.from_user.id)
    if not runs:
        await message.reply_text("✅ Nothing failed, nothing to retry.")
    for run in runs:
        await app.reporter.announce(run, f"🔁 Retrying {run.total} file(s) of <b>{escape(run.name)}</b>…")


@button("retry")
async def retry_button(app, query, args) -> None:
    runs = await app.scheduler.retry(user_id=query.from_user.id)
    await query.answer("Queued" if runs else "Nothing to retry", show_alert=not runs)
    for run in runs:
        await app.reporter.announce(run, f"🔁 Retrying {run.total} file(s) of <b>{escape(run.name)}</b>…")


@button("fails")
async def failures_button(app, query, args) -> None:
    """"📄 Full list" on a failure card: the batch's failed files so far as a
    .txt, links included (a private message)."""
    run = app.scheduler.runs.get(args[0]) if args else None
    if not run or not app.reporter:
        await query.answer("That batch is over; its list came as a .txt.", show_alert=True)
        return
    if run.user_id != query.from_user.id and await app.access.level(query.from_user.id) < Level.SUDO:
        await query.answer("That is not your batch.", show_alert=True)
        return
    await query.answer(await app.reporter.full_list(run, query.from_user.id))


@command("resume", "Continue what was interrupted", Level.SUDO)
async def resume(app, message, args) -> None:
    count = await app.resume()
    await message.reply_text(f"▶️ {count} batch(es) resumed." if count else "Nothing to resume.")


# ── the library ─────────────────────────────────────────────────────
@command("files", "Browse the library", Level.USER, "[name]")
async def files(app, message, args) -> None:
    app.last_query.put(message.from_user.id, args)
    text, markup = await _batches(app, args, 0)
    await message.reply_text(text, reply_markup=markup)


async def _batches(app, query: str, page: int):
    rows, total = await app.store.batches_page(query, page * PAGE, PAGE, "name" if query else "new")
    if not rows:
        return ("📂 The library is empty." if not query else "📂 No batch with that name."), None
    buttons = [[(f"{'🔒 ' if r['locked'] else ''}{clip(r['name'], 42)} · {r['items']}", f"batch:{r['id']}:0")] for r in rows]
    nav = [("◀️", f"lib:{page - 1}")] if page else []
    if (page + 1) * PAGE < total:
        nav.append(("▶️", f"lib:{page + 1}"))
    return f"📂 <b>Library</b> — {total} batch(es), page {page + 1} of {-(-total // PAGE)}", keyboard([*buttons, nav])


@button("lib")
async def library_button(app, query, args) -> None:
    await query.answer()
    text, markup = await _batches(app, app.last_query.get(query.from_user.id, ""), int(args[0]))
    await query.message.edit_text(text, reply_markup=markup)


@button("batch")
async def batch_button(app, query, args) -> None:
    batch_id, offset = args[0], int(args[1])
    batch = await app.store.batch(batch_id)
    if not batch:
        await query.answer("That batch no longer exists.", show_alert=True)
        return
    await query.answer()
    rows, total = await app.store.items_page(batch_id, "", offset, ITEMS_PAGE)
    lines = [f"📦 <b>{escape(clip(batch['name'], 100))}</b>", f"{total} file(s)", ""]
    lines += [f"{r['position']}. {escape(clip(r['title'], 60))}  <i>{human_size(r['size'])}</i>" for r in rows]
    nav = [("◀️", f"batch:{batch_id}:{max(0, offset - ITEMS_PAGE)}")] if offset else []
    if offset + ITEMS_PAGE < total:
        nav.append(("▶️", f"batch:{batch_id}:{offset + ITEMS_PAGE}"))
    await query.message.edit_text("\n".join(lines), reply_markup=keyboard([
        [("📨 Send these", f"send:{batch_id}:{offset}:{ITEMS_PAGE}"), ("📨 Send all from here", f"send:{batch_id}:{offset}:0")],
        nav, [("📂 Library", "lib:0")]]))


@button("send")
async def send_button(app, query, args) -> None:
    batch_id, offset, count = args[0], int(args[1]), int(args[2])
    user_id = query.from_user.id
    if user_id in app.deliveries and not app.deliveries[user_id].done():
        await query.answer("Something is being sent to you already. /stop ends it.", show_alert=True)
        return
    await query.answer("Sending…")
    app.deliveries[user_id] = asyncio.create_task(_deliver(app, user_id, batch_id, offset, count))


@command("stop", "Stop sending you files", Level.USER)
async def stop(app, message, args) -> None:
    task = app.deliveries.pop(message.from_user.id, None)
    running = task is not None and not task.done()
    if running:
        task.cancel()
    await message.reply_text("⏹ Stopped." if running else "Nothing is being sent.")


async def _deliver(app, user_id: int, batch_id: str, offset: int, count: int) -> None:
    sent = missing = 0
    last = offset + count if count else 10**9
    while offset < last:
        rows, total = await app.store.items_page(batch_id, "", offset, min(50, last - offset))
        if not rows:
            break
        for row in rows:
            if await send_file(app, user_id, row["parts"]):
                sent += 1
            else:
                missing += 1
        offset += len(rows)
    note = f"\n⚠️ {missing} could not be sent (removed from the storage channel?)." if missing else ""
    await app.client.send_message(user_id, f"✅ {sent} file(s) sent.{note}")


async def send_file(app, user_id: int, parts: list[dict]) -> bool:
    for part in parts:
        for _ in range(4):
            try:
                await app.client.copy_message(user_id, part["chat_id"], part["message_id"])
                await asyncio.sleep(1.1)  # about what Telegram allows per chat
                break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if wait := flood_seconds(e):
                    await asyncio.sleep(wait + 1)
                    continue
                return False
        else:
            return False
    return bool(parts)


@command("search", "Find files by title", Level.USER, "words")
async def search(app, message, args) -> None:
    if not args:
        await message.reply_text("Usage: <code>/search some words</code>")
        return
    rows = await app.store.search(args, 10)
    if not rows:
        await message.reply_text("Nothing found.")
        return
    lines = [f"🔎 <b>{escape(clip(args, 60))}</b>", ""]
    lines += [f"<b>{n}.</b> {escape(clip(r['title'], 70))}\n      <i>{escape(clip(r['batch_name'], 60))}</i>"
              for n, r in enumerate(rows, 1)]
    picks = [(str(n), f"get:{r['file_id']}") for n, r in enumerate(rows, 1)]
    await message.reply_text("\n".join(lines), reply_markup=keyboard([picks[:5], picks[5:]]))


@button("get")
async def get_button(app, query, args) -> None:
    row = await app.store.file(args[0])
    await query.answer("Sending…" if row else "That file is gone.", show_alert=not row)
    if row and not await send_file(app, query.from_user.id, row["parts"]):
        await app.client.send_message(query.from_user.id, "⚠️ The file could not be sent.")


# ── settings ────────────────────────────────────────────────────────
@command("settings", "Quality, caption, thumbnail", Level.USER)
async def settings(app, message, args) -> None:
    text, markup = await _settings(app, message.from_user.id)
    await message.reply_text(text, reply_markup=markup)


async def _settings(app, user_id: int):
    o = await app.user_options(user_id)
    text = (f"⚙️ <b>Your settings</b>\n\n🎞 Quality: <b>{views.quality_label(o['quality'])}</b>\n"
            f"🔁 Download known files again: <b>{'yes' if o['force'] else 'no'}</b>\n"
            f"✍️ Caption: {escape(o['caption']) if o['caption'] else '<i>none</i>'}\n"
            f"🖼 Thumbnail: {'set' if o['thumb'] else '<i>the default one</i>' if any(o['default_thumbs'].values()) else '<i>from the video</i>'}\n\n"
            "<code>/caption text</code> adds a line to every upload, <code>/caption</code> alone removes it.\n"
            "Send a photo with <code>/thumb</code> as its caption to use it as thumbnail, <code>/thumb</code> alone removes it.")
    picks = [(("● " if q == o["quality"] else "") + views.quality_label(q), f"set:quality:{q}") for q in views.QUALITIES]
    return text, keyboard([picks[:3], picks[3:], [(f"🔁 Download again: {'on' if o['force'] else 'off'}", "set:force")]])


@button("set")
async def set_button(app, query, args) -> None:
    user_id = query.from_user.id
    if args[0] == "quality" and len(args) > 1 and args[1] in views.QUALITIES:
        await app.save_user_options(user_id, quality=args[1])
    elif args[0] == "force":
        await app.save_user_options(user_id, force=not (await app.user_options(user_id))["force"])
    await query.answer("Saved")
    text, markup = await _settings(app, user_id)
    await query.message.edit_text(text, reply_markup=markup)


@command("caption", "Set or remove your caption line", Level.USER, "[text]")
async def caption(app, message, args) -> None:
    await app.save_user_options(message.from_user.id, caption=args[:250])
    await message.reply_text("✍️ Saved." if args else "✍️ Removed.")


@command("thumb", "Set or remove your thumbnail", Level.USER)
async def thumb(app, message, args) -> None:
    user_id = message.from_user.id
    source = message if message.photo else message.reply_to_message
    if not source or not source.photo:
        await app.store.unset(f"thumb:{user_id}")
        await asyncio.to_thread(app.thumb_path(user_id).unlink, True)
        await message.reply_text("🖼 Thumbnail removed.")
        return
    folder = app.settings.data_dir / "thumbs"
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
    raw = Path(await source.download(file_name=str((folder / f"{user_id}.raw").resolve())))
    target = app.thumb_path(user_id)
    result = await proc.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(raw), "-vf",
                             "scale=320:320:force_original_aspect_ratio=decrease", "-q:v", "4", "-y", str(target)], timeout=30)
    await asyncio.to_thread(raw.unlink, True)
    if not result.ok:
        raise StoreError("That picture could not be read.")
    data = await asyncio.to_thread(target.read_bytes)
    await app.store.set(f"thumb:{user_id}", base64.b64encode(data).decode())
    await message.reply_text("🖼 Thumbnail saved.")


@command("defthumb", "Default thumbnail of everybody's videos or documents", Level.OWNER, "video|document [clear]")
async def default_thumb(app, message, args) -> None:
    kind, _, rest = args.lower().partition(" ")
    if kind.rstrip("s") in thumbs.KINDS:
        kind = kind.rstrip("s")
    if kind not in thumbs.KINDS:
        info = await app.thumbs_info()
        state = "   ".join(f"{name}: <b>{'set' if info['thumbs'][k]['set'] else 'none'}</b>"
                           for k, name in (("video", "🎬 Videos"), ("document", "📄 Documents")))
        own = f"\n\n{info['own']} user(s) have a /thumb of their own, which is used instead." if info["own"] else ""
        await message.reply_text(
            f"🖼 <b>Default thumbnails</b>\n\n{state}\n\nThey are used for everybody without a /thumb of their own. "
            "Send a photo with <code>/defthumb video</code> or <code>/defthumb document</code> as its caption, or "
            f"reply to one. <code>/defthumb video clear</code> removes it.{own}")
        return
    if rest.strip() == "clear":
        removed = await app.drop_default_thumb(kind)
        await message.reply_text(f"🖼 The default {kind} thumbnail is removed." if removed else "There is none.")
        return
    source = message if message.photo or message.document else message.reply_to_message
    picture = source and (source.photo or (source.document if str(getattr(source.document, "mime_type", "") or "")
                                           .startswith("image/") else None))
    if not picture:
        raise StoreError(f"Send a photo with /defthumb {kind} as its caption, or reply to one.")
    if (getattr(picture, "file_size", 0) or 0) > thumbs.MAX_BYTES:
        raise StoreError(thumbs.TOO_LARGE)
    data = await source.download(in_memory=True)
    info = (await app.set_default_thumb(kind, bytes(data.getbuffer())))["thumbs"][kind]
    await message.reply_text(f"🖼 Default {kind} thumbnail saved ({info['width']}×{info['height']}). "
                             "Users with a /thumb of their own keep theirs.")


# ── variables ───────────────────────────────────────────────────────
# A value arrives on the second line of the command's own message, and that
# message is deleted at once. Replies are built from describe() only, so they
# never contain a value, and they never repeat what was typed in its place.
VAR_HELP = ("<code>/var NAME site.com [Header]</code> with the value on the second line of the same message "
            "saves your own variable (<code>-</code> instead of a domain: only for plugins). "
            "<code>/var NAME</code> shows it, <code>/var NAME delete</code> removes it.")
VAR_ROOM = 3300  # characters for the lists; Telegram takes 4096 per message


@command("vars", "Your tokens and variables", Level.USER)
async def vars_command(app, message, args) -> None:
    user_id = message.from_user.id
    owner = await app.access.level(user_id) >= Level.OWNER
    own = [_var_line(e, True) for e in app.variables.describe(user_id)]
    shared = [_var_line(e, owner) for e in app.variables.describe(SHARED) if e["set"] or owner]
    own, room = _fit(own, VAR_ROOM // 2)
    shared, _ = _fit(shared, VAR_ROOM - room)
    lines = ["🔑 <b>Your variables</b>", *own, "", "🌐 <b>Shared</b>", *shared, "",
             "Write <code>{{NAME}}</code> in a link of one of its domains; your own one wins over a "
             "shared one of the same name.", VAR_HELP]
    await message.reply_text("\n".join(lines))


@command("var", "Save, show or remove your own variable", Level.USER, "NAME [domains] [Header]")
async def var_command(app, message, args) -> None:
    await _var(app, message, args, message.from_user.id)


@command("sharedvar", "Variables every batch may use", Level.OWNER, "NAME [domains] [Header]")
async def sharedvar_command(app, message, args) -> None:
    await _var(app, message, args, SHARED)


async def _var(app, message, args: str, scope: int) -> None:
    first, newline, value = _var_args(message, args).partition("\n")
    words = first.split()
    deleting = len(words) == 2 and words[1].lower() in ("delete", "remove") and not newline
    saving = bool(newline) or (len(words) > 1 and not deleting)
    if saving and not await _drop(message):  # it may hold the value: gone before anything else
        await message.reply_text("⚠️ I could not delete your message. Please delete it yourself: it holds the value.")
    command_name = "sharedvar" if scope == SHARED else "var"
    try:
        if not words:
            if scope == SHARED:
                await _shared_list(app, message)
            else:
                await message.reply_text(VAR_HELP)
            return
        name = clean_name(words[0])
        by = f"owner:{message.from_user.id}" if scope == SHARED else f"user:{message.from_user.id}"
        if deleting:
            gone = await app.variables.delete(scope, name, by)
            await message.reply_text(f"🗑 <code>{name}</code> removed." if gone else f"<code>{name}</code> is not set.")
        elif not saving:
            await message.reply_text(_var_details(app, scope, name))
        else:
            if len(words) > 3:
                raise VarError("Too many words: the value goes on the second line of the message.")
            hosts = header = None
            if len(words) > 1:
                hosts, header = _typed_hosts(words[1]), words[2] if len(words) > 2 else ""
            if not value.strip() and not app.variables.exists(scope, name):
                raise VarError(f"Put the value on the second line of the same message: /{command_name} "
                               f"{name} {', '.join(hosts) if hosts else 'site.com'}, a line break, the value.")
            await app.variables.put(scope, name, value=value.strip() or None, hosts=hosts, header=header, by=by)
            await message.reply_text(_var_saved(app, scope, name))
    except StoreError as e:  # VarError, NotSaved: their texts never hold a value
        await message.reply_text(f"⚠️ {escape(str(e))}")


def _var_args(message, args: str) -> str:
    """What follows the command, with a line break right after it kept: the
    dispatcher's strip() would turn "/var" + a value on line 2 into a name."""
    text = message.text or ""
    found = re.match(r"/\S+[ \t]*", text)
    return text[found.end():].rstrip() if found else args


def _typed_hosts(text: str) -> list[str]:
    try:
        return clean_hosts(text)
    except VarError:
        # Not the usual message: a value typed into this place would be repeated.
        raise VarError("Domain: up to 10, written like site.com,cdn.site.com (or - for none). "
                       "The value goes on the second line.") from None


async def _drop(message) -> bool:
    try:
        await message.delete()
        return True
    except Exception:
        return False


async def _shared_list(app, message) -> None:
    rows, _ = _fit([_var_line(e, True) for e in app.variables.describe(SHARED)], VAR_ROOM)
    lines = ["🌐 <b>Shared variables</b>", *rows, "",
             VAR_HELP.replace("/var ", "/sharedvar ").replace("your own", "a shared")]
    await message.reply_text("\n".join(lines))


def _fit(lines: list[str], room: int) -> tuple[list[str], int]:
    """As many lines as fit into `room` characters, then how many more."""
    used = 0
    for i, line in enumerate(lines):
        if used + len(line) + 1 > room - 40:
            return [*lines[:i], f"<i>… and {len(lines) - i} more</i>"], used
        used += len(line) + 1
    return lines or ["<i>none</i>"], used


def _where(e: dict) -> str:
    if not e["hosts"]:
        return "no domain: only for plugins"
    return clip(", ".join(e["hosts"]), 90) + (f" · header {e['header']}" if e["header"] else "")


def _var_line(e: dict, show_value: bool) -> str:
    state = ((f"{e['preview']} · {e['length']}" if show_value else "set") if e["set"] else "not set")
    label = f" ({clip(e['label'], 40)})" if e["label"] else ""
    return f"<code>{escape(e['name'])}</code>{escape(label)} {escape(state)} — {escape(_where(e))}"


def _find(app, scope: int, name: str) -> dict | None:
    return next((e for e in app.variables.describe(scope) if e["name"] == name and e["set"]), None)


def _var_details(app, scope: int, name: str) -> str:
    e = _find(app, scope, name)
    if not e:
        shared = _find(app, SHARED, name) if scope != SHARED else None
        if shared:
            return (f"You have no <code>{name}</code> of your own; the shared one is used "
                    f"({escape(_where(shared))}).")
        return f"<code>{name}</code> is not set.\n\n{VAR_HELP}"
    lines = [f"🔑 <code>{name}</code>" + (f" — {escape(e['label'])}" if e["label"] else ""),
             f"Value: {escape(e['preview'])} ({e['length']} characters)", f"Domains: {escape(_where(e))}"]
    if e["help"]:
        lines.append(escape(e["help"]))
    if e["note"]:
        lines.append(f"Note: {escape(e['note'])}")
    if e["updated"]:
        lines.append(f"Changed: {escape(clock.stamp(e['updated']))}")
    if e["hosts"]:
        lines.append(f"Write <code>{{{{{name}}}}}</code> in links of those sites.")
    return "\n".join(lines)


def _var_saved(app, scope: int, name: str) -> str:
    e = _find(app, scope, name) or {"preview": "", "length": 0, "hosts": [], "header": ""}
    text = f"✅ <code>{name}</code> saved ({escape(e['preview'])} · {e['length']} characters) "
    if not e["hosts"]:
        return text + "with no domain: only plugins can use it."
    text += f"for {escape(', '.join(e['hosts']))}" + (f" · header {escape(e['header'])}" if e["header"] else "")
    return text + f".\nWrite <code>{{{{{name}}}}}</code> in links of those sites."


# ── administration ──────────────────────────────────────────────────
@command("stats", "Server, library and sync", Level.SUDO)
async def stats(app, message, args) -> None:
    system, totals, sync = await asyncio.gather(app.system(), app.store.totals(), app.sync.status())
    cache = app.store.cache_stats()
    lines = [f"🕐 {escape(clock.stamp(time.time()))}"]
    if restart := system.get("restart"):  # only where the platform restarts daily (DYNO)
        lines.append(f"♻️ Next platform restart: {restart_text(restart)}, "
                     + ("batches continue by themselves" if restart.get("resumes") else "then /resume"))
    lines += ["", f"🧠 Memory: {system['memory_mb']} MB"
              + (f" of {system['memory_limit_mb']} MB" if system["memory_limit_mb"] else "")]
    if "work_mb" in system:  # the bot's own files; the disk below is shared with whatever else runs there
        lines.append(f"📁 Work folder: {human_size(system['work_mb'] * 1048576)} in {system['work_files']:,} file(s)")
    lines += [f"💾 Disk: {system['disk_free_gb']} GB free", f"⚙️ CPU: {system['cpu']:.0f}%",
              f"⏱ Up: {human_time(system['uptime'])}", "",
              f"📦 {totals['batches']:,} batches, {totals['items']:,} files",
              f"⚡ Memory cache: {cache['size']:,} entries, {cache['hit_rate']}% hits",
              f"🗃 Database: {human_size(system['db_size'])}", ""]
    if not sync["enabled"]:
        lines.append("☁️ MongoDB: not used")
    else:
        lines.append(f"☁️ MongoDB: {'⚠️ ' + escape(sync['error']) if sync['error'] else 'in step'}, {sync['pending']} change(s) to send")
    await message.reply_text("\n".join(lines))


@command("users", "Who has access", Level.SUDO)
async def users(app, message, args) -> None:
    found = await app.access.users()
    lines = [f"<code>{uid}</code> {escape(note)}" for uid, note in found.items()]
    await send_long(message, "👥 <b>Users</b>\n\n" + ("\n".join(lines) or "Only owners and sudo users."), "users")


@command("allow", "Give somebody access", Level.SUDO, "id [name]")
async def allow(app, message, args) -> None:
    user_id, note = _who(message, args)
    await app.access.allow(user_id, note)
    await message.reply_text(f"✅ <code>{user_id}</code> may use the bot.")


@command("deny", "Take access away", Level.SUDO, "id")
async def deny(app, message, args) -> None:
    user_id, _ = _who(message, args)
    removed = await app.access.deny(user_id)
    stopped = await app.scheduler.cancel_user(user_id) if removed else 0
    if not removed:
        await message.reply_text("That id has no access anyway.")
        return
    note = ""
    try:  # their own variables go with the access
        if await app.variables.drop_scope(user_id):
            note = " Their own variables are deleted."
    except StoreError:
        note = " Their own variables could not be deleted now (the database did not answer)."
    await message.reply_text(f"🚫 Removed, {stopped} file(s) stopped.{note}")


def _who(message, args: str) -> tuple[int, str]:
    if args:
        first, _, note = args.partition(" ")
        if not first.lstrip("-").isdigit():
            raise StoreError("Give the numeric id, for example /allow 123456789 Anna")
        return int(first), note.strip()
    reply = message.reply_to_message
    if reply and reply.from_user:
        return reply.from_user.id, reply.from_user.first_name or ""
    raise StoreError("Give an id, or reply to one of that person's messages.")


# ── owner ───────────────────────────────────────────────────────────
@command("cookies", "Sign-in cookies for yt-dlp: status, or send cookies.txt", Level.OWNER, "[clear]")
async def cookies(app, message, args) -> None:
    jar = app.cookies
    if args.lower() in ("clear", "del", "delete", "remove"):
        removed = await jar.clear()
        await message.reply_text("🍪 Removed. yt-dlp downloads now go without cookies." if removed
                                 else "🍪 There were no cookies to remove.")
        return
    source = message if message.document else message.reply_to_message
    if not source or not source.document:
        await message.reply_text(f"{await jar.status_text()}\n\n{cookie_jar.howto_html()}")
        return
    if (source.document.file_size or 0) > cookie_jar.MAX_BYTES:
        await message.reply_text("❌ File too large for a cookie jar (max 1 MB).")
        return
    data = await source.download(in_memory=True)
    text = bytes(data.getbuffer()).decode("utf-8", "replace")
    try:
        await jar.save(text)
    except cookie_jar.CookieError as e:
        # The reason never quotes the file: nothing of it is echoed.
        await message.reply_text(f"❌ Invalid cookie file.\n\n{escape(str(e))}" if e.status == 400
                                 else f"❌ {escape(str(e))}")
        return
    try:
        await source.delete()  # the file holds a live session
    except Exception:
        await message.reply_text("Please delete the cookie file from this chat yourself.")
    await message.reply_text("✅ Cookies saved. They are never shown, logged or put into a backup.\n\n"
                             + await jar.status_text())


WATERMARK_WORDS = {"text": "pdf_mark_text", "style": "pdf_mark_style", "color": "pdf_mark_color",
                   "colour": "pdf_mark_color", "strength": "pdf_mark_opacity", "opacity": "pdf_mark_opacity",
                   "size": "pdf_mark_size"}


@command("watermark", "Text on every page of downloaded PDFs", Level.OWNER,
         "[on|off|text …|style …|color …|strength …|size …|reset]")
async def watermark(app, message, args) -> None:
    word, _, rest = args.partition(" ")
    word = word.lower()
    by = f"/watermark by {message.from_user.id}"
    if word in ("on", "off"):
        await _watermark_change(app, "pdf_mark_enabled", word, by)
    elif word in WATERMARK_WORDS:
        await _watermark_change(app, WATERMARK_WORDS[word], rest, by)  # "/watermark text" alone removes it
    elif word == "reset":
        await _watermark_save(app, options.reset_all, by)
    elif word:
        raise StoreError("Usage: <code>/watermark on</code>, <code>off</code>, <code>text Your text</code>, "
                         "<code>style tiled</code>, <code>color red</code>, <code>strength 30</code>, "
                         "<code>size 120</code> or <code>reset</code>.")
    text, markup = await _watermark_card(app)
    await message.reply_text(text, reply_markup=markup)


@button("wm", Level.OWNER)
async def watermark_button(app, query, args) -> None:
    by = f"/watermark panel by {query.from_user.id}"
    if args and args[0] in ("on", "off"):
        await _watermark_change(app, "pdf_mark_enabled", args[0], by)
    elif len(args) == 2 and args[0] in ("style", "color"):
        await _watermark_change(app, WATERMARK_WORDS[args[0]], args[1], by)
    await query.answer("Saved")
    text, markup = await _watermark_card(app)
    await query.message.edit_text(text, reply_markup=markup)


async def _watermark_change(app, key: str, raw: str, by: str) -> None:
    """One of the watermark's live settings (core/live.py: checked, stored,
    applied), typed as people type it ("Tiled", "30%")."""
    try:
        checked = options.check(app.live, {key: raw})
    except ValueError as e:  # a message for people: the text, a range, a choice
        raise StoreError(escape(str(e))) from None
    await _watermark_save(app, lambda live, by: options.apply(live, checked, by), by)


async def _watermark_save(app, change, by: str) -> None:
    """`change(live, by)`; a store that failed changed nothing (LiveSettings)."""
    try:
        await change(app.live, by)
    except Exception:
        LOG.exception("The watermark settings could not be saved")
        raise StoreError(escape(NOT_SAVED)) from None


async def _watermark_card(app):
    o = options.current(app.settings)
    on, text = o["pdf_mark_enabled"], o["pdf_mark_text"]
    lines = [f"🖋 <b>PDF watermark: {'on' if on else 'off'}</b>", "",
             f"✍️ Text: {escape(text) if text else '<i>none</i>'}",
             f"🎨 Style <b>{escape(o['pdf_mark_style'])}</b>, colour <b>{escape(o['pdf_mark_color'])}</b>",
             f"💧 Strength <b>{o['pdf_mark_opacity']}%</b>, size <b>{o['pdf_mark_size']}%</b>"]
    if on and not text:
        lines += ["", "⚠️ Nothing is written yet: the text is empty."]
    if not pdfmark.available():
        lines += ["", "⚠️ pikepdf is not installed, so PDFs are uploaded without a mark: "
                      "<code>pip install -r requirements-pdf.txt</code>"]
    lines += ["", "<code>/watermark text Your text</code> (Latin letters, at most 80), <code>style</code>, "
                  "<code>color</code>, <code>strength 3-100</code>, <code>size 25-200</code>, <code>reset</code>.",
              "PDFs downloaded from now on get it; files already in the library stay as they are."]
    picks = [(("● " if s == o["pdf_mark_style"] else "") + s, f"wm:style:{s}") for s in pdfmark.STYLES]
    colours = [(("● " if c == o["pdf_mark_color"] else "") + c, f"wm:color:{c}") for c in pdfmark.COLORS]
    return "\n".join(lines), keyboard([[("🔴 Turn off" if on else "🟢 Turn on", f"wm:{'off' if on else 'on'}")],
                                       picks[:3], picks[3:], colours])


@command("backup", "Save the library to the backup channel now", Level.OWNER, "[force]")
async def backup(app, message, args) -> None:
    force = args.strip().lower() == "force"  # only past a pending restore, never past a damaged file
    refusal = await app.backup_refusal(force)
    if refusal:
        await message.reply_text(f"⚠️ {escape(refusal)}")
        return
    note = await message.reply_text("⏳ Making a backup…")
    try:
        link, size = await app.backup(force)
    except StoreError as e:
        await note.edit_text(f"⚠️ {escape(str(e))}")
        return
    await note.edit_text(f"✅ Backup stored ({human_size(size)}).\n{link}")


@command("restore", "Merge a backup (reply to it); only adds, never removes", Level.OWNER)
async def restore(app, message, args) -> None:
    source = message if message.document else message.reply_to_message
    if not source or not source.document:
        await message.reply_text("Reply to a backup file with /restore. It only <b>adds</b> what is missing here.")
        return
    note = await message.reply_text("⏳ Reading the backup…")
    path = Path(await source.download(file_name=str((app.settings.data_dir / "incoming.db.gz").resolve())))
    try:
        counts = await app.store.merge_backup(path)
    except StoreError as e:
        await note.edit_text(f"⚠️ {escape(str(e))}")
        return
    finally:
        await asyncio.to_thread(path.unlink, True)
    unreadable = counts.pop("unreadable", 0)
    lines = ["✅ <b>Merged.</b> Nothing was removed.", "", *(f"{table}: +{n:,}" for table, n in counts.items())]
    if unreadable:
        lines += ["", f"🛠 The backup was damaged: {unreadable:,} unreadable row(s) were left out, the rest is in."]
    await note.edit_text("\n".join(lines))


@command("log", "The log file", Level.OWNER)
async def log(app, message, args) -> None:
    def read() -> bytes:
        with open(app.logs.path, "rb") as f:
            f.seek(max(0, app.logs.path.stat().st_size - 2 * 1024 * 1024))
            return f.read()
    document = BytesIO(await asyncio.to_thread(read) or b"(empty)")
    document.name = "telebatch.log"
    await message.reply_document(document)


@command("restart", "Restart; running batches continue afterwards", Level.OWNER)
async def restart(app, message, args) -> None:
    await message.reply_text("♻️ Restarting…")
    app.request_stop(restart=True)


@command("ping", "Is the bot alive?", Level.USER)
async def ping(app, message, args) -> None:
    started = time.perf_counter()
    note = await message.reply_text("🏓")
    await note.edit_text(f"🏓 {(time.perf_counter() - started) * 1000:.0f} ms")
