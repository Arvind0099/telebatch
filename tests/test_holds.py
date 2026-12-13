"""Sites refusing the server: one wait at a time, told once per streak."""
import asyncio
import unittest

from telebatch.config import ConfigError, Settings, live_specs
from telebatch.core.errors import Deferred, JobError, is_permanent
from telebatch.core.holds import Holds
from telebatch.core.live import LiveSettings, Runtime


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class HoldsTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.holds = Holds(clock=self.clock, wall=lambda: 1_800_000_000 + self.clock.now)

    def test_one_wait_at_a_time(self):
        h, c = self.holds, self.clock
        self.assertEqual((h.active(), h.waiting("youtube"), h.streak("youtube")), ([], False, 0))
        self.assertTrue(h.refused("youtube", 1, 600), "user 1 is told")
        self.assertEqual((h.waiting("youtube"), h.left("youtube"), h.streak("youtube")), (True, 600, 1))
        self.assertEqual(h.ends("youtube"), 1_800_000_000 + 1000 + 600)
        self.assertFalse(h.waiting("vimeo") or h.waiting(""))
        c.now += 300
        self.assertFalse(h.refused("youtube", 1, 600), "told once")
        self.assertTrue(h.refused("youtube", 2, 600), "another user is told too")
        self.assertEqual((h.left("youtube"), h.streak("youtube")), (300, 1), "a refusal inside the wait does not extend it")
        c.now += 300
        self.assertFalse(h.waiting("youtube"))
        self.assertEqual((h.active(), h.ends("youtube")), ([], 0.0))

    def test_streaks(self):
        h, c = self.holds, self.clock
        h.refused("youtube", 1, 60)
        c.now += 61
        self.assertFalse(h.refused("youtube", 1, 60), "a second wait in the same streak: no second message")
        self.assertEqual((h.streak("youtube"), h.waiting("youtube")), (2, True))
        self.assertTrue(h.worked("youtube"), "a download that works ends the streak")
        self.assertEqual((h.streak("youtube"), h.waiting("youtube"), h.active()), (0, False, []))
        self.assertFalse(h.worked("youtube"), "nothing to end")
        self.assertTrue(h.refused("youtube", 1, 60), "a new streak: told again")
        self.assertEqual(h.active(), ["youtube"])


class DeferredTest(unittest.TestCase):
    def test_not_a_job_error(self):
        d = Deferred("youtube", "HTTP 403: it blocks the server's IP", "ERROR: HTTP Error 403", "yt-dlp …", site="YouTube")
        self.assertNotIsInstance(d, JobError, "never retried, failed or counted")
        self.assertFalse(is_permanent(d))
        self.assertEqual((d.key, d.site, str(d)), ("youtube", "YouTube", "HTTP 403: it blocks the server's IP"))
        self.assertEqual(Deferred("x", "r").site, "x")


class SettingsTest(unittest.TestCase):
    def test_defaults_and_checks(self):
        s = Settings.from_env({}, demo=True)
        self.assertEqual((s.block_wait_minutes, s.youtube_fallback_clients), (30, "tv_samsung,web_embedded"))
        s = Settings.from_env({"BLOCK_WAIT_MINUTES": "0", "YOUTUBE_FALLBACK_CLIENTS": "off"}, demo=True)
        self.assertEqual((s.block_wait_minutes, s.youtube_fallback_clients), (0, ""))
        s = Settings.from_env({"YOUTUBE_FALLBACK_CLIENTS": " mweb, tv_simply ,mweb"}, demo=True)
        self.assertEqual(s.youtube_fallback_clients, "mweb,tv_simply")
        with self.assertRaises(ConfigError) as caught:
            Settings.from_env({"BLOCK_WAIT_MINUTES": "241", "YOUTUBE_FALLBACK_CLIENTS": "tv;rm -rf"}, demo=True)
        self.assertEqual(len(caught.exception.problems), 2)

    def test_both_are_live(self):
        env = Settings.from_env({"BLOCK_WAIT_MINUTES": "45", "YOUTUBE_FALLBACK_CLIENTS": "off"}, demo=True)
        live, stored = LiveSettings(live_specs(env)), {}

        async def save(key, value):
            stored[key] = value

        async def unset(key):
            stored.pop(key, None)

        async def load():
            return dict(stored)
        live.attach_store(load, save, unset)
        s = Runtime(env, live)
        self.assertEqual([spec.key for spec in live.specs("YouTube")], ["block_wait_minutes", "youtube_fallback_clients"])
        self.assertEqual((s.block_wait_minutes, s.youtube_fallback_clients), (45, ""))
        self.assertEqual(live.item("youtube_fallback_clients")["shown"], "off")
        self.assertEqual(live.item("block_wait_minutes")["shown"], "45 min")

        async def change():
            await live.set("block_wait_minutes", "0")
            await live.set("youtube_fallback_clients", " mweb, tv_simply ,mweb")
        asyncio.run(change())
        self.assertEqual((s.block_wait_minutes, s.youtube_fallback_clients), (0, "mweb,tv_simply"))
        self.assertEqual(live.item("block_wait_minutes")["shown"], "fail at once")
        self.assertEqual(stored, {"block_wait_minutes": 0, "youtube_fallback_clients": "mweb,tv_simply"})
        spec = live.spec("youtube_fallback_clients")
        self.assertEqual((spec.parse("OFF"), spec.parse("none"), spec.parse("")), ("", "", ""))
        for bad in ("tv;rm -rf", "a,,b c", "--exec x", "x" * 41):
            with self.assertRaises(ValueError, msg=bad):
                spec.parse(bad)
        with self.assertRaises(ValueError):
            live.spec("block_wait_minutes").parse("241")


if __name__ == "__main__":
    unittest.main()
