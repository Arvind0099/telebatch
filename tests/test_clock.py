"""TIMEZONE: one zone for everything people read; stored times stay UTC."""
import asyncio
import logging
import sys
import unittest
from datetime import UTC, datetime

from telebatch import app as app_module
from telebatch.config import ConfigError, Settings
from telebatch.log import ZonedFormatter
from telebatch.utils import clock


def utc(*args) -> float:
    return datetime(*args, tzinfo=UTC).timestamp()


class ClockTest(unittest.TestCase):
    def tearDown(self):
        clock.set_zone("UTC")  # module-wide: never leak into the next test

    def test_names(self):
        self.assertEqual(clock.resolve("Asia/Kolkata")[0], "Asia/Kolkata")
        for name in ("", None, "utc", "UTC", "Etc/UTC", "Z", "GMT", " utc "):
            self.assertEqual(clock.resolve(name), ("UTC", UTC), name)
        for bad in ("IST", "Mars/Base", "../x", "/etc/localtime", "America", "Asia/Kol kata", "Asia/\x00x", "x" * 99):
            with self.assertRaisesRegex(ValueError, "tz database name", msg=bad):
                clock.resolve(bad)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            clock.resolve("IST")
        self.assertEqual(clock.set_zone("Europe/Berlin"), "Europe/Berlin")
        with self.assertRaises(ValueError):
            clock.set_zone("Nowhere/Else")
        self.assertEqual(clock.name(), "Europe/Berlin", "a refused zone changes nothing")

    def test_india(self):
        clock.set_zone("Asia/Kolkata")
        self.assertEqual(clock.fmt(0), "1970-01-01 05:30")
        self.assertEqual((clock.label(0), clock.offset(0)), ("IST", "UTC+05:30"))
        self.assertEqual(clock.stamp(utc(2026, 12, 13, 8, 35)), "13 Dec 2026, 14:05 IST")
        self.assertEqual(clock.day_start(utc(2026, 12, 13, 20, 0)), utc(2026, 12, 13, 18, 30), "after 00:00 IST")
        self.assertEqual(clock.describe()["zone"], "Asia/Kolkata")

    def test_daylight_saving(self):
        clock.set_zone("Europe/Berlin")
        self.assertEqual(clock.label(utc(2026, 1, 15, 12)), "CET")
        self.assertEqual(clock.label(utc(2026, 7, 15, 12)), "CEST")
        self.assertEqual(clock.offset(utc(2026, 7, 15, 12)), "UTC+02:00")
        spring, autumn = utc(2026, 3, 29, 12), utc(2026, 10, 25, 12)
        self.assertEqual(clock.next_day(spring) - clock.day_start(spring), 23 * 3600)
        self.assertEqual(clock.next_day(autumn) - clock.day_start(autumn), 25 * 3600)
        self.assertEqual(clock.fmt(clock.day_start(spring), "%H:%M"), "00:00")

    def test_numeric_abbreviation_and_odd_input(self):
        clock.set_zone("America/Sao_Paulo")
        self.assertEqual((clock.label(), clock.offset()), ("UTC-03:00", "UTC-03:00"))
        for bad in (None, 0, float("nan"), float("inf"), 10**20, "x"):
            self.assertEqual(clock.stamp(bad), "–", bad)
        for bad in (float("nan"), 10**20, "x"):
            self.assertEqual(clock.fmt(bad), "–", bad)
        self.assertTrue(clock.label(float("nan")))  # never raises

    def test_settings(self):
        self.assertEqual(Settings.from_env({}, demo=True).timezone, "UTC")
        self.assertEqual(Settings.from_env({"TZ": ":/etc/localtime"}, demo=True).timezone, "UTC")
        self.assertEqual(Settings.from_env({"TZ": "Asia/Kolkata"}, demo=True).timezone, "Asia/Kolkata")
        self.assertEqual(Settings.from_env({"TIMEZONE": "Europe/Berlin", "TZ": "Asia/Kolkata"}, demo=True).timezone,
                         "Europe/Berlin")
        with self.assertRaises(ConfigError) as caught:
            Settings.from_env({"TIMEZONE": "Mars/Base", "HEAVY_SLOTS": "0"}, demo=True)
        self.assertIn("TIMEZONE", str(caught.exception))
        self.assertIn("HEAVY_SLOTS", str(caught.exception), "reported together with the rest")

    def test_log_lines(self):
        clock.set_zone("Asia/Kolkata")
        record = logging.LogRecord("telebatch.x", logging.INFO, __file__, 1, "hello", None, None)
        record.created = 0
        line = ZonedFormatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S").format(record)
        self.assertEqual(line, "1970-01-01 05:30:00 hello")
        clock.set_zone("UTC")
        self.assertEqual(ZonedFormatter("%(asctime)s").format(record), "1970-01-01 00:00:00", "a change applies at once")


class LoopTest(unittest.TestCase):
    def test_loop_choice_is_explained(self):
        factory, note = app_module.loop_factory()
        if sys.platform == "win32":
            self.assertIsNone(factory)
            self.assertIn("Windows", note)
        elif factory is None:
            self.assertIn("uvloop", note)
        else:
            self.assertEqual(note, "")
            with asyncio.Runner(loop_factory=factory) as runner:
                self.assertEqual(runner.run(asyncio.sleep(0, "ok")), "ok")
