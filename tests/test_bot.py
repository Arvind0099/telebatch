"""Commands and buttons with a pretend Telegram."""
import asyncio
import shutil
import subprocess
import time
import unittest
from collections import Counter
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

from telebatch.app import App
from telebatch.bot import control, handlers, router, views
from telebatch.bot.access import Access, Level
from telebatch.bot.reporter import Reporter
from telebatch.cookies import CookieJar
from telebatch.core.batchfile import parse_batch
from telebatch.core.live import Runtime
from telebatch.core.models import Job, Lane, Outcome, Run, State
from telebatch.core.variables import Variables
from telebatch.db.sqlite import STARTING, NotReady
from telebatch.storage.telegram import TelegramStorage, message_link
from telebatch.utils import clock
from telebatch.utils.cache import TTLCache
from tests.helpers import SETTINGS, CoreTest, FakeSource

OWNER, SUDO, USER, STRANGER = 1, 2, 3, 99


class FloodWait(Exception):
    value = 1


class Message:
    def __init__(self, client, text="", user=USER, **extra):
        self.client, self.text, self.caption, self.from_user = client, text, None, SimpleNamespace(id=user, first_name="T<b>")
        self.document = self.photo = self.reply_to_message = None
        self.edits, self.markup = [], None
        self.__dict__.update(extra)

    async def reply_text(self, text, reply_markup=None):
        note = Message(self.client, text)
        note.markup = reply_markup
        self.client.replies.append(note)
        return note

    async def reply_document(self, document, **_):
        self.client.documents.append(document)

    async def edit_text(self, text, reply_markup=None):
        if self.client.edit_errors:
            raise self.client.edit_errors.pop(0)
        self.text, self.markup = text, reply_markup
        self.edits.append(text)

    async def edit_reply_markup(self, markup):
        self.markup = markup

    async def download(self, in_memory=False, file_name=None):
        return BytesIO(self.data)

    async def delete(self):
        self.client.deleted.append(self)

    def buttons(self):
        return [b.callback_data for row in self.markup.inline_keyboard for b in row] if self.markup else []


class Query:
    def __init__(self, data, message, user=USER):
        self.data, self.message, self.from_user, self.alerts = data, message, SimpleNamespace(id=user), []

    async def answer(self, text="", show_alert=False):
        self.alerts.append((text, show_alert))


class Client:
    def __init__(self):
        self.replies, self.documents, self.deleted, self.copied, self.edit_errors = [], [], [], [], []
        self.sent, self.fail, self.send_errors, self.is_connected = [], [], [], False

    async def send_message(self, chat_id, text, reply_markup=None, **_):
        if self.send_errors:
            raise self.send_errors.pop(0)
        message = Message(self, text, chat_id)
        message.markup = reply_markup
        self.replies.append(message)
        return message

    async def send_document(self, chat_id=None, document=None, **kw):
        if self.fail:
            raise self.fail.pop(0)
        self.sent.append(("document", document, {**kw, "chat_id": chat_id}))
        return SimpleNamespace(id=len(self.sent), chat=SimpleNamespace(id=-1001234), pin=self.pin)

    async def send_video(self, chat_id=None, video=None, **kw):
        if self.fail:
            raise self.fail.pop(0)
        await kw["progress"](50, 100)
        self.sent.append(("video", video, kw))
        return SimpleNamespace(id=len(self.sent), chat=SimpleNamespace(id=-1001234))

    async def pin(self, **_):
        self.pinned = True

    async def copy_message(self, *args):
        if self.fail:
            raise self.fail.pop(0)
        self.copied.append(args)


class BotTest(CoreTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.c = self.core(source=FakeSource(delay=0.02))
        await self.c.__aenter__()
        client = Client()
        app = SimpleNamespace(
            settings=Runtime(replace(self.c.env, owner_ids=(OWNER,), sudo_ids=(SUDO,)), self.c.live), live=self.c.live,
            store=self.c.store,
            scheduler=self.c.scheduler, sync=self.c.sync, client=client, pending=TTLCache(60), last_query=TTLCache(60), deliveries={},
            sources=self.c.scheduler.sources, cookies=CookieJar(self.c.store))
        app.access = Access(app.settings, self.c.store)
        app.variables = self.c.scheduler.variables = Variables(self.c.store)
        await app.variables.load()
        for name in ("user_options", "save_user_options", "thumb_path", "announce", "resume", "file_key", "default_name",
                     "default_thumb", "set_default_thumb", "drop_default_thumb", "thumbs_info"):
            setattr(app, name, getattr(App, name).__get__(app))

        async def system():
            return {"memory_mb": 100, "memory_limit_mb": 512, "disk_free_gb": 5, "uptime": 60, "cpu": 1.0, "db_size": 1}
        app.system = system
        app.reporter = Reporter(app)
        self.c.scheduler.on_finished.append(app.reporter.finished)
        self.app, self.client = app, client
        await app.access.allow(USER, "Anna")

    async def asyncTearDown(self):
        await self.c.__aexit__()

    async def say(self, text, user=USER, **extra):
        self.client.replies.clear()
        await router.dispatch_command(self.app, Message(self.client, text, user, **extra))
        return self.client.replies[-1] if self.client.replies else None

    async def press(self, data, message=None, user=USER):
        query = Query(data, message or Message(self.client), user)
        await router.dispatch_button(self.app, query)
        return query

    async def offer(self, text, name="Physics.txt", user=USER):
        self.client.replies.clear()
        message = Message(self.client, user=user, document=SimpleNamespace(file_name=name, file_size=len(text)), data=text.encode())
        await handlers.on_document(self.app, message)
        return self.client.replies[-1]

    async def test_levels(self):
        for user, level in ((OWNER, 3), (SUDO, 2), (USER, 1), (STRANGER, 0)):
            self.assertEqual(await self.app.access.level(user), level)
        self.assertIn("private bot", (await self.say("/start", STRANGER)).text)
        self.assertIn("private bot", (await self.say("/status", STRANGER)).text)
        for command in router.COMMANDS.values():
            if command.level >= Level.SUDO:
                self.assertIsNone(await self.say(f"/{command.name}", USER), command.name)
                self.assertIsNone(await self.say(f"/{command.name}", STRANGER), command.name)
        self.assertNotIn("/backup", (await self.say("/help", USER)).text)
        self.assertIn("/backup", (await self.say("/help", OWNER)).text)
        self.assertEqual((await self.press("set:quality:360", user=STRANGER)).alerts[0][1], True)
        self.assertIn("&lt;b&gt;", (await self.say("/start", USER)).text)

    async def test_control_panel(self):
        live = self.app.live
        self.assertIsNone(await self.say("/control", SUDO), "owners only, and invisible to others")
        self.assertNotIn("/control", (await self.say("/help", SUDO)).text)
        panel = await self.say("/control", OWNER)
        self.assertIn("<b>Speed</b>", panel.text)
        self.assertTrue(all(d.startswith("ctl:") and len(d.encode()) <= 64 for d in panel.buttons()))
        self.assertIn("ctl:g:Speed", panel.buttons())

        query = await self.press("ctl:g:Speed", panel, OWNER)
        self.assertIn("ctl:up:heavy_slots", panel.buttons())
        query = await self.press("ctl:up:heavy_slots", panel, OWNER)
        self.assertEqual((live.get("heavy_slots"), self.app.settings.heavy_slots), (3, 3))
        self.assertEqual(query.alerts[-1], ("Big downloads: 3", False))
        self.assertIn("Big downloads at once</b>: 3 ✏️", panel.text)
        self.assertIn("ctl:rs:heavy_slots", panel.buttons())
        self.assertEqual(await self.c.store.get("setting:heavy_slots"), 3)

        denied = await self.press("ctl:up:heavy_slots", panel, SUDO)
        self.assertEqual((denied.alerts[-1][1], live.get("heavy_slots")), (True, 3))
        await live.set("heavy_slots", 32)
        top = await self.press("ctl:up:heavy_slots", panel, OWNER)
        self.assertEqual(top.alerts[-1], ("That is the highest value.", True))
        await self.press("ctl:rs:heavy_slots", panel, OWNER)
        self.assertFalse(live.is_changed("heavy_slots"))
        await self.press("ctl:nx:auto_resume", panel, OWNER)
        self.assertFalse(self.app.settings.auto_resume)
        for stale in ("ctl:up:gone_setting", "ctl:g:Nowhere", "ctl:zz:heavy_slots", "ctl"):
            self.assertEqual((await self.press(stale, panel, OWNER)).alerts[-1], (control.STALE, True), stale)
        self.assertIn("/control timezone", (await self.press("ctl:ed:timezone", panel, OWNER)).alerts[-1][0])
        self.assertIn("(1–32)", (await self.press("ctl:i:heavy_slots", panel, OWNER)).alerts[-1][0])
        self.assertIn("(0–1000000 MB, 0 = no limit)", (await self.press("ctl:i:max_file_mb", panel, OWNER)).alerts[-1][0])
        self.assertEqual(live.changed(), ["auto_resume"], "looking changes nothing")
        await self.press("ctl:close", panel, OWNER)
        self.assertIn(panel, self.client.deleted)

    async def test_control_typed(self):
        live = self.app.live
        self.assertIn("allowed range is 1 to 32", (await self.say("/control heavy_slots 99", OWNER)).text)
        self.assertEqual((await self.say("/control HEAVY_SLOTS 4", OWNER)).text, "✅ <b>Big downloads at once</b>: 2 → 4")
        self.assertEqual(self.app.settings.heavy_slots, 4)
        self.assertIn("Range: 1 to 32", (await self.say("/control heavy_slots", OWNER)).text)
        self.assertIn("back to the default: 2", (await self.say("/control heavy_slots default", OWNER)).text)
        self.assertIn("no limit", (await self.say("/control max_file_mb off", OWNER)).text)
        self.assertEqual(live.get("max_file_mb"), 0)
        self.assertEqual((await self.say("/control job_timeout 45", OWNER)).text,
                         "✅ <b>Time limit per file</b>: 0 min → 45 min")
        self.assertEqual(self.app.settings.job_timeout, 45 * 60)
        self.assertIn("Unknown setting", (await self.say("/control nope 1", OWNER)).text)
        self.assertEqual((await self.say("/control log_level debug", OWNER)).text, "✅ <b>Log detail</b>: INFO → DEBUG")
        self.assertIn("choose one of", (await self.say("/control log_level loud", OWNER)).text)
        self.assertIn("back to the default: INFO", (await self.say("/control log_level reset", OWNER)).text)
        self.assertEqual((await self.say("/control attempts\n3", OWNER)).text, "✅ <b>Tries per file</b>: 2 → 3")
        await self.say("/control attempts default", OWNER)
        self.assertIn("tz database name", (await self.say("/control timezone IST", OWNER)).text)
        self.assertIsNone(await self.say("/control heavy_slots 5", SUDO))
        self.assertEqual(self.app.settings.heavy_slots, 2)

        async def down(*_):
            raise ConnectionError("disk gone")
        with mock.patch.object(self.c.store, "set", down), self.assertLogs("telebatch.bot", "ERROR"):
            self.assertIn("Not saved", (await self.say("/control attempts 3", OWNER)).text)
        self.assertFalse(live.is_changed("attempts"))

    async def test_upload_transmissions_allow_the_highest_setting(self):
        from telebatch.bot.client import make_client
        from telebatch.config import UPLOAD_SLOTS_MAX
        client = make_client(replace(self.c.env, api_id=1, api_hash="x" * 32, bot_token="1:x"))
        self.assertEqual(client.max_concurrent_transmissions, UPLOAD_SLOTS_MAX)
        self.assertEqual(UPLOAD_SLOTS_MAX, self.app.live.spec("upload_slots").hi)

    async def test_allow_and_deny(self):
        self.assertIn("may use", (await self.say("/allow 77 Bob", SUDO)).text)
        self.assertEqual(await self.app.access.level(77), Level.USER)
        self.assertIn("numeric", (await self.say("/allow bob", SUDO)).text)
        self.assertIn("already", (await self.say(f"/allow {OWNER}", SUDO)).text)
        self.assertIn("Removed", (await self.say("/deny 77", SUDO)).text)
        self.assertEqual(await self.app.access.level(77), Level.NOBODY)

    async def test_batch_from_file_to_summary(self):
        card = await self.offer("A: http://x/a\nB: http://x/gone\nnope\nA again: http://x/a")
        self.assertIn("2 link(s)", card.text)
        self.assertIn("1 repeated", card.text)
        token = card.buttons()[0].split(":")[1]
        await self.press(f"new:{token}:480", card)
        self.assertIn("480p", card.text)
        other = await self.press(f"new:{token}:go", card, user=SUDO)
        self.assertIn("expired", other.alerts[0][0], "only the sender may start it")
        await self.press(f"new:{token}:go", card)
        twice = await self.press(f"new:{token}:go", card)
        self.assertIn("expired", twice.alerts[0][0])
        await self.c.idle()
        await self.wait_for(lambda: "Done" in card.text)
        self.assertIn("1 uploaded", card.text)
        self.assertIn("retry:all", card.buttons())
        self.assertEqual((await self.app.user_options(USER))["quality"], "480")
        document = self.client.sent[-1][1]
        again = parse_batch(document.getvalue(), document.name)
        self.assertEqual([i.url for i in again.items], ["http://x/gone"])

    async def test_batch_that_is_known_completely(self):
        for _ in range(2):
            card = await self.offer("A: http://x/a")
            await self.press(f"new:{card.buttons()[0].split(':')[1]}:go", card)
            await self.c.idle()
            await self.wait_for(lambda card=card: "Done" in card.text)
        self.assertIn("1 were in the library", card.text)
        self.assertEqual(self.app.reporter._cards, {})

    async def test_bad_files(self):
        self.assertIn("No links", (await self.offer("nothing")).text)
        self.assertIn(".txt", (await self.offer("x", "a.exe")).text)
        big = Message(self.client, document=SimpleNamespace(file_name="a.txt", file_size=99 * 1024 * 1024))
        await handlers.on_document(self.app, big)
        self.assertIn("too big", self.client.replies[-1].text)
        await handlers.on_links(self.app, Message(self.client, "look: http://x/pasted and more"))
        self.assertIn("1 link(s)", self.client.replies[-1].text)
        await handlers.on_links(self.app, Message(self.client, "hello"))
        self.assertIn("/status", self.client.replies[-1].text)

    async def test_several_batches_in_one_file(self):
        text = ("Intro: http://x/i\n[[Polity]]\nC1: http://x/p1\nC2: http://x/s\n[[History]] C1: http://x/s\n"
                + "\n".join(f"bad <{i}>" for i in range(7)))
        self.client.documents.clear()
        card = await self.offer(text, "Mixed & more.txt")
        for part in ("3 batches", "Mixed &amp; more — 1", "Polity — 2", "History — 1", "4 link(s) (7 line(s) skipped)",
                     "1 link(s) are in more than one batch", "Line 6: no link — “bad &lt;0&gt;”", "attached file"):
            self.assertIn(part, card.text)
        [skipped] = self.client.documents
        self.assertEqual(skipped.name, "Skipped lines of Mixed & more.txt")
        content = skipped.getvalue().decode()
        self.assertIn("Line 6: bad <0>\n   → no link", content)
        self.assertEqual(content.count("→ no link"), 7)
        await self.press(f"new:{card.buttons()[0].split(':')[1]}:go", card)
        self.assertEqual(card.text, "🚀 4 file(s) in 3 batches queued… (1 repeated link(s): downloaded once, "
                                    "added to each batch)")
        runs = self.c.scheduler.runs_of(USER)
        self.assertEqual([r.name for r in runs], ["Mixed & more", "Polity", "History"])
        await self.c.idle()
        await self.wait_for(lambda: sum("Done" in m.text for m in self.client.replies) == 3)
        self.assertEqual(self.c.source.calls["http://x/s"], 1)

    async def test_problems_without_links_and_pasted_headers(self):
        self.client.documents.clear()
        reply = await self.offer("\n".join(f"nothing {i}" for i in range(9)))
        self.assertIn("No links found", reply.text)
        self.assertEqual(reply.text.count("• "), 5)
        self.assertEqual(len(self.client.documents), 1, "the full list as a file")
        await handlers.on_links(self.app, Message(self.client, "[[Pasted]]\nA: http://x/a\n[[Two]] B: http://x/b"))
        self.assertIn("2 batches", self.client.replies[-1].text)

    async def test_cancel_a_number_that_is_in_several_batches(self):
        self.c.source.delay = 5
        await self.c.scheduler.submit_many(USER, parse_batch("[[A]]\nA1: http://x/a1\nA2: http://x/a2\n[[B]]\n"
                                                             "B1: http://x/b1\n").groups())
        reply = await self.say("/cancel 1")
        self.assertIn("File 1 is in 2 of your batches", reply.text)
        jobs = {j.batch_name: j for run in self.c.scheduler.runs_of(USER) for j in run.jobs.values() if j.position == 1}
        self.assertEqual(reply.buttons(), [f"cjob:{jobs['A'].id}", f"cjob:{jobs['B'].id}"])
        await self.app.access.allow(77)
        self.assertIn("not your file", (await self.press(f"cjob:{jobs['B'].id}", reply, user=77)).alerts[0][0])
        await self.press(f"cjob:{jobs['B'].id}", reply)
        self.assertEqual(reply.text, "🛑 File 1 of <b>B</b> cancelled.")
        self.assertIn("over already", (await self.press(f"cjob:{jobs['B'].id}", reply)).alerts[0][0])
        self.assertIn("File 1 cancelled", (await self.say("/cancel 1")).text)
        self.assertIn("not in your queue", (await self.say("/cancel 9")).text)
        self.assertEqual([j.title for run in self.c.scheduler.runs_of(USER) for j in run.jobs.values()], ["A2"])

    async def test_long_answers_come_with_the_full_text(self):
        message = Message(self.client)
        self.client.documents.clear()
        short = await router.send_long(message, "<b>short</b>")
        self.assertEqual((short.text, self.client.documents), ("<b>short</b>", []))
        rows = [f"<b>{i}</b> Name &amp; co" for i in range(400)]
        head = await router.send_long(message, "\n".join(rows), "users")
        self.assertLessEqual(len(head.text), 4096)
        self.assertTrue(head.text.endswith("… the full text is attached."))
        self.assertEqual(head.text.count("<b>"), head.text.count("</b>"))
        [document] = self.client.documents
        self.assertEqual(document.name, "users.txt")
        full = document.getvalue().decode()
        self.assertEqual(full.splitlines()[-1], "399 Name & co", "plain text, nothing left out")
        cut = await router.send_long(message, "<i>" + "x" * 5000 + "</i>")
        self.assertTrue(cut.text.startswith("<i>x") and "</i>\n\n…" in cut.text, "a cut tag is closed")
        for i in range(60):
            await self.app.access.allow(1000 + i, "N" * 80)
        self.client.documents.clear()
        self.assertIn("full text is attached", (await self.say("/users", SUDO)).text)
        self.assertEqual(len(self.client.documents), 1)

    async def test_default_thumbnails_from_the_bot(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg is not installed")
        png = self.folder / "pic.png"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=300x600", "-frames:v", "1",
                        "-y", str(png)], check=True)
        data = png.read_bytes()
        self.assertIsNone(await self.say("/defthumb video", USER, photo=SimpleNamespace(file_size=len(data)), data=data))
        self.assertIn("Send a photo", (await self.say("/defthumb video", OWNER)).text)
        saved = await self.say("/defthumb videos", OWNER, photo=SimpleNamespace(file_size=len(data)), data=data)
        self.assertIn("Default video thumbnail saved (160×320)", saved.text)
        self.assertIn("Videos: <b>set</b>", (await self.say("/defthumb", OWNER)).text)
        self.assertIn("the default one", (await self.say("/settings", USER)).text)
        storage = TelegramStorage(self.client, replace(SETTINGS, storage_chat=-1001234), self.app.user_options)
        from telebatch.sources import Fetched
        doc = self.folder / "a.pdf"
        doc.write_bytes(b"%PDF")
        job = Job(USER, "b", "B", 1, "T", "http://x", "f", "720", Lane.LIGHT)
        await storage.upload(job, Fetched(doc), self.folder)
        self.assertIsNone(self.client.sent[-1][2]["thumb"], "documents have no default yet")
        reply = Message(self.client, document=SimpleNamespace(file_size=len(data), mime_type="image/png"), data=data)
        await self.say("/defthumb document", OWNER, reply_to_message=reply)
        await storage.upload(job, Fetched(doc), self.folder)
        self.assertTrue(self.client.sent[-1][2]["thumb"].endswith(".jpg"))
        await self.app.save_user_options(USER)  # a user's own /thumb wins
        options = {**await self.app.user_options(USER), "thumb": str(self.folder / "gone.jpg")}
        await storage._send(job, "document", doc, "", options, self.folder)
        self.assertIsNone(self.client.sent[-1][2]["thumb"], "a picture that vanished is left out, not an error")
        self.assertIn("removed", (await self.say("/defthumb document clear", OWNER)).text)
        self.assertIn("There is none", (await self.say("/defthumb document clear", OWNER)).text)
        self.assertIn("not a picture", (await self.say("/defthumb video", OWNER, photo=SimpleNamespace(file_size=3),
                                                       data=b"abc")).text)

    async def test_cancel_needs_a_second_tap_and_the_right_person(self):
        self.c.source.delay = 5
        run = await self.c.scheduler.submit(USER, "Mine", parse_batch("A: http://x/a\nB: http://x/b").items)
        message = Message(self.client)
        self.assertIn("not your batch", (await self.press(f"cancel:{run.id}:yes", message, user=77)).alerts[0][0]
                      if not await self.app.access.allow(77) else "")
        await self.press(f"cancel:{run.id}", message)
        self.assertEqual(run.open, 2)
        self.assertEqual(message.buttons(), [f"cancel:{run.id}:yes", f"keep:{run.id}"])
        self.assertIn("2 cancelled", views.summary(run) if await self.c.scheduler.cancel_run(run.id) else "")
        self.assertIn("over already", (await self.press(f"cancel:{run.id}:yes")).alerts[0][0])
        self.assertIn("Nothing of yours", (await self.say("/cancel")).text)

    async def test_cancel_command(self):
        self.c.source.delay = 5
        run = await self.c.scheduler.submit(USER, "Mine", parse_batch("A: http://x/a\nB: http://x/b").items)
        self.assertIn("File 2 cancelled", (await self.say("/cancel 2")).text)
        self.assertIn("not in your queue", (await self.say("/cancel 2")).text)
        await self.c.scheduler.submit(USER, "Other", parse_batch("C: http://x/c").items)
        self.assertIn("Which one", (await self.say("/cancel")).text)
        await self.press("cancel:all")
        self.assertEqual((run.open, self.c.scheduler.runs_of(USER)), (0, []))

    async def test_library_and_delivery(self):
        await self.c.scheduler.submit(USER, "Lib & more", parse_batch("\n".join(f"T{i}: http://x/{i}" for i in range(25))).items)
        await self.c.idle()
        listing = await self.say("/files")
        batch = next(b for b in listing.buttons() if b.startswith("batch:"))
        await self.press(batch, listing)
        self.assertIn("Lib &amp; more", listing.text)
        batch_id = batch.split(":")[1]
        for data in listing.buttons():
            self.assertLessEqual(len(data.encode()), 64)
        original, asyncio_sleep = handlers.asyncio.sleep, asyncio.sleep
        handlers.asyncio.sleep = lambda s: asyncio_sleep(0)
        try:
            self.client.fail = [FloodWait(), KeyError("gone"), KeyError("gone")]
            await self.press(f"send:{batch_id}:20:0", listing)
            await self.app.deliveries[USER]
        finally:
            handlers.asyncio.sleep = original
        self.assertEqual(len(self.client.copied), 3)
        self.assertIn("3 file(s) sent", self.client.replies[-1].text)
        self.assertIn("2 could not", self.client.replies[-1].text)
        found = await self.say("/search T7")
        await self.press(found.buttons()[0])
        self.assertEqual(len(self.client.copied), 4)
        self.assertIn("Usage", (await self.say("/search")).text)
        self.assertIn("No batch", (await self.say("/files zzz")).text)

    async def test_settings_status_stats(self):
        card = await self.say("/settings")
        await self.press("set:quality:1080", card)
        await self.press("set:force", card)
        await self.press("set:quality:nonsense", card)
        options = await self.app.user_options(USER)
        self.assertEqual((options["quality"], options["force"]), ("1080", True))
        await self.say("/caption by <me>")
        self.assertIn("by &lt;me&gt;", (await self.say("/settings")).text)
        self.assertIn("Nothing is running", (await self.say("/status")).text)
        stats = (await self.say("/stats", SUDO)).text
        self.assertIn("batches", stats)
        self.assertTrue(stats.startswith("🕐 ") and stats.splitlines()[0].endswith(clock.label()), stats)
        self.assertIn("Anna", (await self.say("/users", SUDO)).text)
        self.assertIn("nothing to retry", (await self.say("/retry")).text)

    async def test_starting_and_backup_refusals(self):
        self.app.ready = False  # Telegram delivers before the library is open
        self.assertIn("starting", (await self.say("/stats", OWNER)).text)
        self.assertIn("starting", (await self.press("status:x")).alerts[0][0])
        self.client.replies.clear()
        await router.dispatch_message(self.app, Message(self.client, "a: http://x/a"), handlers.on_links)
        self.assertIn("starting", self.client.replies[-1].text)
        self.assertEqual(self.c.scheduler.runs, {})
        self.app.ready = True

        async def loading(*_):
            raise NotReady(STARTING)
        self.client.replies.clear()
        await router._guarded(lambda text: self.client.send_message(0, text), loading)
        self.assertIn("still loading", self.client.replies[-1].text)

        self.app.db = self.c.db
        self.app.backup_refusal = App.backup_refusal.__get__(self.app)
        await self.c.store.meta_set("restore_pending", "The backup file can't be read: <b>")
        reply = (await self.say("/backup", OWNER)).text
        self.assertIn("did not work", reply)
        self.assertIn("&lt;b&gt;", reply)
        self.c.db.damaged = "database disk image is malformed"
        self.assertIn("/restart repairs it", (await self.say("/backup force", OWNER)).text)
        self.c.db.damaged = ""

    async def test_cookies_are_checked_and_stay_secret(self):
        def document(data: bytes, size: int = 0):
            return Message(self.client, document=SimpleNamespace(file_name="c.txt", file_size=size or len(data)), data=data)
        status = (await self.say("/cookies", OWNER)).text
        self.assertIn("not set", status)
        self.assertIn("robots.txt", status, "the export how-to")
        self.assertIn("Invalid cookie file", (await self.say("/cookies", OWNER, reply_to_message=document(b"hello"))).text)
        self.assertIn("too large", (await self.say("/cookies", OWNER, reply_to_message=document(b"x", 2 << 20))).text)
        expiry = int(time.time()) + 30 * 86400
        line = f".youtube.com\tTRUE\t/\tTRUE\t{expiry}\tSID\tsupersecret"
        pasted = ".example.com  TRUE  /  FALSE  0  theme  dark-secret"  # spaces instead of tabs
        good = document(f"\ufeff# Netscape\r\n{line}\r\n#HttpOnly_{line}\n{pasted}\n".encode())
        reply = await self.say("/cookies", OWNER, reply_to_message=good)
        self.assertIn("Cookies saved", reply.text)
        self.assertIn("<b>3</b> cookies (2 YouTube/Google, 2 login)", reply.text)
        self.assertIn("valid until", reply.text)
        self.assertNotIn("supersecret", reply.text)
        self.assertIn(good, self.client.deleted)
        self.assertIsNone(await self.say("/cookies", SUDO))
        grant = await App.cookies_for(self.app, self.folder)
        saved = grant.path.read_text()
        self.assertTrue(saved.startswith("# Netscape HTTP Cookie File\n"))
        self.assertIn("supersecret", saved)
        self.assertIn(".example.com\tTRUE\t/\tFALSE\t0\ttheme\tdark-secret", saved)
        grant.rejected()
        status = (await self.say("/cookies", OWNER)).text
        self.assertIn("Rejected by YouTube", status)
        self.assertNotIn("secret", status.replace("never shown", ""))
        self.assertIn("Removed", (await self.say("/cookies clear", OWNER)).text)
        self.assertIn("no cookies", (await self.say("/cookies remove", OWNER)).text)
        self.assertIsNone(await App.cookies_for(self.app, self.folder))

    async def test_hold_notice_and_card(self):
        text = views.hold_notice("You<Tube>", "HTTP 403 & more", 30)
        self.assertIn("You&lt;Tube&gt;", text)
        self.assertIn("30 min", text)
        self.assertIn("Nothing is marked failed", text)
        run = Run(user_id=USER, batch_id="b", name="B")
        for i, held in enumerate(("youtube", "youtube", "")):
            job = Job(USER, "b", "B", i, "t", "u", f"f{i}", "720", Lane.HEAVY)
            if held:
                job.hints["held"] = held
            run.jobs[job.id] = job
        self.assertIn("🚧 2 YouTube link(s) wait", views.card(run))

    async def test_variables_are_deleted_and_never_echoed(self):
        secret = "tok-1234567890-abcdef"

        async def send(text, user=USER):
            message = Message(self.client, text, user)
            self.client.replies.clear()
            await router.dispatch_command(self.app, message)
            text = "\n".join(r.text for r in self.client.replies)
            self.assertNotIn(secret, text)
            self.assertNotIn(secret.upper(), text)
            return message, text

        message, reply = await send(f"/var site_token site.com,cdn.site.com Authorization\n  {secret}  ")
        self.assertIn(message, self.client.deleted, "the message with the value is gone at once")
        self.assertIn("<code>SITE_TOKEN</code> saved (••••cdef · 21 characters) for site.com, cdn.site.com", reply)
        self.assertIn("header Authorization", reply)
        self.assertIn("{{SITE_TOKEN}}", reply)
        self.assertEqual(self.app.variables.get(USER, "SITE_TOKEN"), secret)
        self.assertEqual(self.app.variables.headers_for(USER, "https://cdn.site.com/a"), {"Authorization": secret})
        self.assertEqual(self.app.variables.get(SUDO, "SITE_TOKEN"), "", "personal: for its owner only")
        # mistakes are answered without repeating what was typed
        for text, answer in ((f"/var TOKEN {secret}", "Domain: up to 10"), (f"/var TOKEN site.com X-Key {secret}", "Too many"),
                             (f"/var \n{secret}", "/var NAME site.com"), (f"/var TOKEN site.com\n{secret}\nmore", "line breaks"),
                             ("/var TOKEN site.com", "second line"), (f"/var 1x site.com\n{secret}", "Name:")):
            message, reply = await send(text)
            self.assertIn(message, self.client.deleted, text)
            self.assertIn(answer, reply, text)
        self.assertEqual(self.app.variables.count(USER), 1)
        # changing where it goes needs the value again; the note-free re-save of the same target does not
        _, reply = await send("/var site_token evil.com Authorization")
        self.assertIn("Enter the value again", reply)
        _, reply = await send("/var site_token cdn.site.com,site.com Authorization")
        self.assertIn("saved", reply)
        details = (await self.say("/var site_token")).text
        self.assertIn("Value: ••••cdef (21 characters)", details)
        self.assertNotIn(secret, details)
        # shared ones: the owner's command; users see only that one is set
        self.assertIsNone(await self.say("/sharedvar CDN cdn.example.com\nshared-value-123", USER))
        _, reply = await send("/sharedvar cdn cdn.example.com\nshared-value-123", OWNER)
        self.assertIn("<code>CDN</code> saved (••••-123", reply)
        listed = (await self.say("/vars")).text
        self.assertIn("<code>SITE_TOKEN</code> ••••cdef · 21", listed)
        self.assertIn("<code>CDN</code> set — cdn.example.com", listed)
        self.assertNotIn("shared-value-123", listed)
        self.assertIn("<code>CDN</code> ••••-123 · 16", (await self.say("/vars", OWNER)).text)
        self.assertIn("CDN", (await self.say("/sharedvar", OWNER)).text)
        self.assertIn("removed", (await self.say("/sharedvar CDN delete", OWNER)).text)
        self.assertIn("is not set", (await self.say("/sharedvar CDN delete", OWNER)).text)
        # access taken away: their own variables go with it
        self.assertIn("Their own variables are deleted", (await self.say(f"/deny {USER}", SUDO)).text)
        self.assertEqual((self.app.variables.count(USER), self.app.variables.get(USER, "SITE_TOKEN")), (0, ""))
        self.assertIsNone(await self.c.store.get(f"secret:vars:{USER}"))

    async def test_long_variable_lists_fit_one_message(self):
        for i in range(20):
            await self.app.variables.put(USER, f"MY_{i:02d}_{'X' * 30}", value=f"value-{i:04d}-long-enough",
                                         hosts=" ".join(f"host{j}.example-domain.com" for j in range(10)), header="X-Key")
        for i in range(60):
            await self.app.variables.put(0, f"SHARED_{i:02d}_{'Y' * 28}", value=f"shared-{i:04d}-long-enough",
                                         hosts=" ".join(f"cdn{j}.example-domain.com" for j in range(10)))
        for user in (USER, OWNER):
            text = (await self.say("/vars", user)).text
            self.assertLess(len(text), 4096)
            self.assertIn("more</i>", text)
        self.assertLess(len((await self.say("/sharedvar", OWNER)).text), 4096)

    async def test_errors_do_not_leak(self):
        async def broken(app, message, args):
            raise RuntimeError("database password is 123")
        router.COMMANDS["broken"] = router.Command("broken", "", Level.USER, broken)
        try:
            with self.assertLogs("telebatch.bot", "ERROR"):
                reply = await self.say("/broken")
            self.assertNotIn("123", reply.text)
        finally:
            del router.COMMANDS["broken"]

    async def test_card_edits_respect_flood_limits(self):
        self.c.source.delay = 5
        run = await self.c.scheduler.submit(USER, "Mine", parse_batch("A: http://x/a").items)
        message = Message(self.client)
        await self.app.reporter.attach(run, message)
        card = self.app.reporter._cards[run.id]
        self.client.edit_errors = [FloodWait()]
        await self.app.reporter._edit(card, "x")
        self.assertGreater(card.next_edit, time.monotonic() + 2)
        self.client.edit_errors = [type("MessageIdInvalid", (Exception,), {})()]
        await self.app.reporter._edit(card, "y")
        self.assertNotIn(run.id, self.app.reporter._cards)

    # ── the failure card ────────────────────────────────────────────
    async def failing_run(self, n, name="Mine & co", slow="a"):
        """A batch kept open by a slow video, with n documents that fail at once."""
        self.c.source.delay = 120
        lines = [f"Slow: http://x/{slow}"] + [f"T<b>{i}: http://x/tok-SECRET/gone{i}.pdf" for i in range(n)]
        run = await self.c.scheduler.submit(USER, name, parse_batch("\n".join(lines)).items)
        card = Message(self.client)
        await self.app.reporter.attach(run, card)
        await self.wait_for(lambda: len(run.failures) == n and not run.recording)
        return run, card

    @staticmethod
    def fake_failure(run, position):
        run.failures.append({"position": position, "title": f"Late {position}", "reason": "timed out",
                             "stage": "download", "kind": "network", "ts": time.time()})

    async def test_failure_card_is_one_message_edited_slowly(self):
        run, card = await self.failing_run(100)
        reporter = self.app.reporter
        self.client.replies.clear()
        await reporter.tick(1000.0)
        self.assertEqual(len(self.client.replies), 1, "one message for 100 failures")
        message = self.client.replies[0]
        text = message.text
        self.assertTrue(text.startswith("❌ <b>100 failed</b> so far — Mine &amp; co"), text)
        self.assertIn("Not available: 100", text)
        self.assertIn("• 101. T&lt;b&gt;99 — HTTP Error 404", text.splitlines()[3], "the newest first")
        self.assertIn("…and 92 earlier", text)
        self.assertIn("/retry re-queues the failed ones.", text)
        self.assertNotIn("http", text)
        self.assertNotIn("SECRET", text)
        self.assertLess(len(text), 3900)
        self.assertEqual(message.buttons(), [f"fails:{run.id}"])
        self.fake_failure(run, 200)
        await reporter.tick(1010.0)
        self.assertEqual(message.edits, [], "at most every 30 s")
        await reporter.tick(1031.0)
        self.assertEqual(len(message.edits), 1)
        self.assertIn("101 failed", message.text)
        self.assertIn("Network or temporary: 1", message.text)
        await reporter.tick(1100.0)
        self.assertEqual(len(message.edits), 1, "nothing new, nothing edited")
        self.assertEqual(len(self.client.replies), 1)
        # Stopped: one last edit, and the list with the links as a .txt.
        await self.c.scheduler.cancel_run(run.id)
        await self.c.idle()
        await self.wait_for(lambda: views.FAIL_STOPPED in message.text and self.client.sent)
        self.assertTrue(message.text.startswith("❌ <b>101 failed</b> — Mine"), "no 'so far' any more")
        self.assertEqual(message.buttons(), [], "the .txt replaces the Full list button")
        self.assertIn("Cancelled", card.text)
        _, document, extra = self.client.sent[-1]
        self.assertEqual((extra["chat_id"], len(self.client.sent)), (USER, 1))
        self.assertTrue(extra["caption"].startswith("❌ 100 failed file(s) of the stopped batch"), extra["caption"])
        again = parse_batch(document.getvalue(), document.name)
        self.assertEqual(len(again.items), 100)
        self.assertIn("SECRET", document.getvalue().decode(), "the private .txt keeps the links")
        self.assertNotIn(run.id, reporter._fails)
        self.assertEqual(len(self.client.replies), 1)

    async def test_failure_card_gone_or_flooded(self):
        run, _ = await self.failing_run(2)
        reporter, fails = self.app.reporter, self.app.reporter._fails[run.id]
        self.client.replies.clear()
        self.client.send_errors = [FloodWait()]
        await reporter._refresh_failures(fails, 1000.0)
        self.assertIsNone(fails.message)
        await reporter._refresh_failures(fails, 1010.0)
        self.assertIsNone(fails.message, "a failed send waits its turn too")
        await reporter._refresh_failures(fails, 1031.0)
        message = fails.message
        self.assertEqual((message.text.split("\n")[0], self.client.replies), ("❌ <b>2 failed</b> so far — Mine &amp; co", [message]))
        self.fake_failure(run, 9)
        self.client.edit_errors = [type("MessageNotModified", (Exception,), {})()]
        await reporter._refresh_failures(fails, 1100.0)
        self.assertEqual(fails.shown[0], 3, "not modified: it counts as shown")
        self.fake_failure(run, 10)
        self.client.edit_errors = [type("MessageIdInvalid", (Exception,), {})()]
        await reporter._refresh_failures(fails, 1200.0)
        self.assertTrue(fails.dead)
        self.fake_failure(run, 11)
        await reporter._refresh_failures(fails, 1300.0)
        await reporter.finished(run)
        self.assertEqual((self.client.replies, message.edits), ([message], []), "a deleted card is never sent again")

    async def test_start_dashboard_button(self):
        def public(url):
            self.app.settings = Runtime(replace(self.app.settings.env, public_url=url, admin_password="pw"),
                                        self.app.settings.live)
        public("bot.example")
        self.assertIsNone((await self.say("/start", USER)).markup, "no http(s): no button")

        class Refusing(Message):
            async def reply_text(self, text, reply_markup=None):
                if reply_markup is not None:  # what Telegram says to an IP or localhost
                    raise type("ButtonUrlInvalid", (Exception,), {})()
                return await super().reply_text(text)
        public("http://203.0.113.5:8080")
        await handlers.start(self.app, Refusing(self.client, "/start", USER), "")
        self.assertIn("Hi", self.client.replies[-1].text, "the help still arrives")
        self.assertIsNone(self.client.replies[-1].markup)
        public("https://bot.example")
        markup = (await self.say("/start", USER)).markup
        self.assertEqual([b.url for row in markup.inline_keyboard for b in row], ["https://bot.example"])

    async def test_failure_card_buttons(self):
        run, _ = await self.failing_run(9)
        reporter, fails = self.app.reporter, self.app.reporter._fails[run.id]
        self.app.settings = Runtime(replace(self.app.settings.env, public_url="http://localhost:8080", admin_password="pw"),
                                    self.app.settings.live)
        self.client.send_errors = [type("ButtonUrlInvalid", (Exception,), {})()]
        await reporter._refresh_failures(fails, 1000.0)
        self.assertTrue(fails.no_url, "Telegram refused the address")
        self.assertEqual(fails.message.buttons(), [f"fails:{run.id}"], "the card went out without it")
        other, _ = await self.failing_run(1, "Other", slow="b")
        self.app.settings = Runtime(replace(self.app.settings.env, public_url="https://bot.example"), self.app.settings.live)
        await reporter._refresh_failures(reporter._fails[other.id], 1000.0)
        markup = reporter._fails[other.id].message.markup
        self.assertEqual([b.url for row in markup.inline_keyboard for b in row], ["https://bot.example/failed"])
        # 📄 Full list: the failed files so far, privately, at most once a minute
        query = await self.press(f"fails:{run.id}")
        self.assertEqual(query.alerts, [("Sent.", False)])
        _, document, extra = self.client.sent[-1]
        self.assertEqual((extra["chat_id"], len(parse_batch(document.getvalue(), "x.txt").items)), (USER, 9))
        self.assertIn("9 failed file(s) so far", extra["caption"])
        self.assertIn("a moment ago", (await self.press(f"fails:{run.id}")).alerts[0][0])
        await self.app.access.allow(77)
        self.assertIn("not your batch", (await self.press(f"fails:{other.id}", user=77)).alerts[0][0])
        self.assertIn("over", (await self.press("fails:nope")).alerts[0][0])
        self.client.fail = [FloodWait()]
        self.assertIn("try again", (await self.press(f"fails:{other.id}")).alerts[0][0])
        self.assertEqual(len(self.client.sent), 1)

    async def test_batch_over_within_a_tick_sends_no_card(self):
        self.c.source.delay = 0.01
        run = await self.c.scheduler.submit(USER, "Quick", parse_batch("A: http://x/gone1.pdf\nB: http://x/b").items)
        card = Message(self.client)
        await self.app.reporter.attach(run, card)
        await self.c.idle()
        await self.wait_for(lambda: "Done" in card.text and self.client.sent)
        self.assertEqual(self.client.replies, [], "the summary and the .txt say it")
        self.assertTrue(self.client.sent[-1][2]["caption"].startswith("❌ 1 failed file(s), with reasons."))
        self.assertEqual(self.app.reporter._fails, {})

    async def test_cancel_during_a_slow_edit_keeps_the_summary(self):
        self.c.source.delay = 5
        run = await self.c.scheduler.submit(USER, "Race", parse_batch("A: http://x/a").items)
        gate, calls = asyncio.Event(), []

        class Slow(Message):
            async def edit_text(self, text, reply_markup=None):
                calls.append(text)
                if len(calls) == 1:  # the live card's edit is on its way
                    await gate.wait()
                await super().edit_text(text, reply_markup)
        card = Slow(self.client)
        await self.app.reporter.attach(run, card)
        ticking = asyncio.create_task(self.app.reporter.tick(1000.0))
        try:
            await self.wait_for(lambda: calls)
            await self.c.scheduler.cancel_run(run.id)
            await self.wait_for(lambda: run.id not in self.c.scheduler.runs)
            await asyncio.sleep(0.05)
            self.assertEqual(len(calls), 1, "finished() waits for the edit on its way")
        finally:
            gate.set()
            await ticking
        await self.c.idle()
        await self.wait_for(lambda: len(card.edits) == 2)
        self.assertIn("📦", card.edits[0])
        self.assertIn("Cancelled", card.text, "the stale edit landed first")

    async def test_stopping_sends_nothing_new(self):
        run, card = await self.failing_run(2)
        other, other_card = await self.failing_run(1, "Other", slow="b")
        reporter = self.app.reporter
        await reporter._refresh_failures(reporter._fails[run.id], 1000.0)
        message = reporter._fails[run.id].message
        replies = len(self.client.replies)
        await reporter.stop()
        self.assertEqual(len(self.client.replies), replies, "no first card while stopping")
        self.assertIn(views.FAIL_RESTART, message.text)
        self.assertNotIn("/retry re-queues", message.text)
        self.assertEqual(len(message.edits), 1)
        for status in (card, other_card):
            self.assertIn("Restarting", status.text)
        await reporter.tick(5000.0)
        self.assertEqual((len(self.client.replies), len(message.edits)), (replies, 1))

    async def test_watermark_command(self):
        store = self.app.store
        for user in (SUDO, USER):  # the owner's alone
            self.assertIsNone(await self.say("/watermark on", user))
            self.assertEqual((await self.press("wm:on", user=user)).alerts, [("You have no access.", True)])
        self.assertIsNone(await store.get("setting:pdf_mark_enabled"))
        card = await self.say("/watermark", OWNER)
        self.assertIn("PDF watermark: off", card.text)
        self.assertIn("wm:on", card.buttons())
        self.assertTrue(all(len(data.encode()) <= 64 for data in card.buttons()))
        card = await self.say("/watermark on", OWNER)
        self.assertIn("PDF watermark: on", card.text)
        self.assertIn("Nothing is written yet", card.text)
        card = await self.say("/watermark text <b>Library</b> & co", OWNER)
        self.assertIn("&lt;b&gt;Library&lt;/b&gt; &amp; co", card.text)
        self.assertNotIn("Nothing is written yet", card.text)
        self.assertEqual(await store.get("setting:pdf_mark_text"), "<b>Library</b> & co")
        for wrong, why in (("text हिंदी", "Latin letters"), ("strength 1", "3 to 100"), ("size big", "whole number"),
                           ("style sideways", "choose one of"), ("sideways", "Usage")):
            self.assertIn(why, (await self.say(f"/watermark {wrong}", OWNER)).text, wrong)
        self.assertEqual(await store.get("setting:pdf_mark_text"), "<b>Library</b> & co", "a refused value changes nothing")
        card = await self.say("/watermark strength 35%", OWNER)
        self.assertIn("Strength <b>35%</b>", card.text)
        query = await self.press("wm:style:tiled", Message(self.client), OWNER)
        labels = [b.text for row in query.message.markup.inline_keyboard for b in row]
        self.assertIn("● tiled", labels)
        self.assertEqual((await store.get("setting:pdf_mark_style"), query.alerts), ("tiled", [("Saved", False)]))
        await self.press("wm:color:red", query.message, OWNER)
        self.assertIn("colour <b>red</b>", query.message.text)
        await self.press("wm:off", query.message, OWNER)
        self.assertIn("PDF watermark: off", query.message.text)
        card = await self.say("/watermark text", OWNER)  # alone: no text
        self.assertIn("Text: <i>none</i>", card.text)
        await self.say("/watermark reset", OWNER)
        for key in ("pdf_mark_enabled", "pdf_mark_text", "pdf_mark_style", "pdf_mark_color", "pdf_mark_opacity"):
            self.assertIsNone(await store.get(f"setting:{key}"), key)  # back to the environment's values

    # ── storage ─────────────────────────────────────────────────────
    async def test_telegram_upload_retries_the_send_only(self):
        storage = TelegramStorage(self.client, replace(SETTINGS, storage_chat=-1001234, split_mb=1), self.app.user_options)
        job = Job(USER, "b", "B<1>", 3, "T & co", "http://x", "f", "720", Lane.LIGHT)
        path = self.folder / "big.zip"
        path.write_bytes(b"z" * (2 * 1024 * 1024 + 5))
        from telebatch.sources import Fetched
        from telebatch.storage import telegram
        original, real_sleep = telegram.asyncio.sleep, asyncio.sleep
        telegram.asyncio.sleep = lambda s: real_sleep(0)
        try:
            self.client.fail = [FloodWait()]
            parts = await storage.upload(job, Fetched(path), self.folder)
            self.assertEqual([p.size for p in parts], [1024 * 1024, 1024 * 1024, 5])
            self.assertEqual((job.progress.stage, job.progress.part, job.progress.parts), ("uploading", 3, 3))
            job.state = State.UPLOADING
            self.assertAlmostEqual(job.work_done()[1], 2 / 3, msg="two parts up, the third at 0 %")
            job.progress.update(5, 5)
            self.assertEqual(job.work_done(), (1.0, 1.0))
            self.assertEqual(parts[0].link, "https://t.me/c/1234/1")
            self.assertIn("T &amp; co", self.client.sent[0][2]["caption"])
            self.assertIn("Part 1/3", self.client.sent[0][2]["caption"])
            self.assertFalse(path.exists())
            small = self.folder / "s.pdf"
            small.write_bytes(b"x")
            self.client.fail = [OSError("a"), OSError("b"), OSError("c")]
            with self.assertRaisesRegex(Exception, "upload failed"):
                await storage.upload(job, Fetched(small), self.folder)
        finally:
            telegram.asyncio.sleep = original
        self.assertEqual(message_link(12, 3), "")
        self.assertTrue(await storage.put_backup(small, "x"))
        self.assertTrue(self.client.pinned)


class ViewTest(unittest.TestCase):
    def run_with(self, n):
        run = Run(1, "b", "Name <x> " + "y" * 300)
        for i in range(n):
            job = Job(1, "b", run.name, i, "Title <b> " + "z" * 300, "http://x", f"f{i}", "720", Lane.HEAVY)
            job.state = State.DOWNLOADING
            job.progress.start("Downloading")
            job.progress.update(50, 100)
            run.jobs[job.id] = job
        run.counts = Counter({Outcome.UPLOADED: 3, Outcome.FAILED: 1})
        return run

    def test_messages_fit_and_are_escaped(self):
        for n in (0, 1, 500):
            text = views.card(self.run_with(n))
            self.assertLess(len(text), 4096)
            self.assertNotIn("<x>", text)
        slots = {k: {"busy": 1, "limit": 2} for k in ("heavy", "light", "upload")}
        self.assertLess(len(views.overview([self.run_with(3)] * 60, slots, "sys")), 4096)
        self.assertLess(len(views.summary(self.run_with(0))), 4096)
        parsed = parse_batch("\n".join(["bad"] * 900 + ["T" * 500 + ": http://x/" + "y" * 900]))
        self.assertLess(len(views.preview("n" * 900, parsed, "720", True)), 4096)
        self.assertLess(len(router.help_text(Level.OWNER)), 4096)
        job = Job(1, "b", "B" * 900, 1, "T" * 900, "u", "f", "720", Lane.HEAVY)
        self.assertLess(len(TelegramStorage.caption(job, "Part 1/2", {"caption": "c" * 900})), 1024)

    def test_failure_card_fits_and_is_escaped(self):
        for n in (0, 1, 500):
            run = self.run_with(0)
            run.failures = [{"position": i, "title": "<i>" + "t " * 200, "reason": "a\n<b>" + "r" * 300,
                             "stage": "download", "kind": ("missing", "network", "blocked", "signin", "limits")[i % 5],
                             "ts": 1.0} for i in range(n)]
            for ending in (None, views.FAIL_FINISHED):
                text = views.failure_card(run, ending)
                self.assertLess(len(text), 3900)
                self.assertNotIn("<i>", text)
                self.assertNotIn("<b>r", text)
                self.assertNotIn("\n<", text)
            if n == 500:
                self.assertIn(" · other kinds: 100", text)
                self.assertIn("earlier", text)

    def test_time_left_on_the_card(self):
        run = self.run_with(2)
        self.assertIn("⏳ 2 left\n", views.card(run) + "\n", "unknown: no time")
        light = Job(1, "b", "B", 9, "Doc", "http://x/d.pdf", "fd", "720", Lane.LIGHT)
        run.jobs[light.id] = light
        run.eta_s = 6 * 3600 + 20 * 60 + 35
        self.assertEqual(views.left_line(run), "⏳ 3 left (🎬 2 + 📄 1) · ~6h 20m")
        run.eta_s = 20
        self.assertTrue(views.left_line(run).endswith("· ~1m"), "never under a minute: no edit per second")
        job = next(iter(run.jobs.values()))
        job.progress.hold("Merging", "processing")
        self.assertIn("Merging · 50 B / 100 B", views.job_line(job))
        self.assertNotIn("/s", views.job_line(job))
        job.state = State.UPLOADING
        job.progress.start("Uploading Part 2/3", stage="uploading", part=2, parts=3)
        job.progress.update(10, 100)
        job.progress.set(10, 4096, 30)
        self.assertIn("4.0 KB/s · 30s · part 2/3", views.job_line(job))
        self.assertTrue(views.job_line(job).startswith("📤"))
