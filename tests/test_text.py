import json
import logging
import tempfile
import time
import unittest
from pathlib import Path

from telebatch.config import ConfigError, Settings, load_env_file
from telebatch.core.batchfile import batch_name, dump_batch, parse_batch
from telebatch.log import LogSystem
from telebatch.utils.cache import LRU, TTLCache
from telebatch.utils.masking import Masker, mask
from telebatch.utils.text import bar, human_size, human_time, safe_name

GOOD = {"API_ID": "1", "API_HASH": "hashhash", "BOT_TOKEN": "123456:ABC", "OWNER_ID": "5 6,7",
        "STORAGE_CHAT": "-100123"}


class BatchFileTest(unittest.TestCase):
    def test_txt(self):
        got = parse_batch("﻿# list\n\nUnit 1: Force: part 2: https://a.b/x?u=https://c.d/y\n"
                          "https://a.b/dir/My%20Notes.pdf\nनया पाठ - https://a.b/h\nno link here\n"
                          "Dup: https://a.b/h\nBad: https://\n".encode())
        self.assertEqual([(i.position, i.title, i.url) for i in got.items], [
            (1, "Unit 1: Force: part 2", "https://a.b/x?u=https://c.d/y"),
            (2, "My Notes", "https://a.b/dir/My%20Notes.pdf"), (3, "नया पाठ", "https://a.b/h")])
        self.assertEqual((len(got.problems), got.duplicates), (2, 1))

    def test_json(self):
        for data in ([{"title": "A", "url": "https://a/1"}, "https://a/2"], {"A": "https://a/1", "B": ["https://a/2", "k"]},
                     {"items": [{"name": "A", "link": "https://a/1"}, {"url": "https://a/2"}]}):
            got = parse_batch(json.dumps(data), "x.json")
            self.assertEqual([i.url for i in got.items], ["https://a/1", "https://a/2"], data)
        self.assertIn("not valid JSON", parse_batch("{", "x.json").problems[0])
        self.assertTrue(parse_batch("5", "x.json").problems)
        self.assertEqual(parse_batch(b"\xff\xfe\x00", "x.txt").items, [])

    def test_limit_and_round_trip(self):
        got = parse_batch("\n".join(f"T{i}: https://a/{i}" for i in range(20)), limit=5)
        self.assertEqual((len(got.items), len(got.problems)), (5, 1))
        again = parse_batch(dump_batch([(i.title, i.url) for i in got.items]))
        self.assertEqual([i.url for i in again.items], [i.url for i in got.items])
        self.assertEqual(batch_name(" My  batch.TXT"), "My batch")
        self.assertEqual(batch_name(""), "Untitled batch")


class ConfigTest(unittest.TestCase):
    def test_good(self):
        s = Settings.from_env(GOOD)
        self.assertEqual((s.owner_ids, s.storage_chat, s.dashboard_enabled), ((5, 6, 7), -100123, False))
        self.assertNotIn("hashhash", repr(s))

    def test_all_problems_at_once(self):
        with self.assertRaises(ConfigError) as caught:
            Settings.from_env({"API_ID": "x", "HEAVY_SLOTS": "0", "AUTO_RESUME": "maybe", "ADMIN_PASSWORD": "short"})
        text = str(caught.exception)
        for key in ("API_ID", "API_HASH", "BOT_TOKEN", "OWNER_ID", "STORAGE_CHAT", "HEAVY_SLOTS", "AUTO_RESUME",
                    "ADMIN_PASSWORD"):
            self.assertIn(key, text)

    def test_api_settings(self):
        s = Settings.from_env({"API_CORS_ORIGINS": "https://Tools.example.com/, http://127.0.0.1:8080 "
                                                   "https://tools.example.com"}, demo=True)
        self.assertEqual(s.api_cors_origins, ("https://tools.example.com", "http://127.0.0.1:8080"))
        self.assertEqual((s.api_enabled, s.api_rate_per_minute, s.api_max_open_files), (True, 60, 20000))
        self.assertEqual(Settings.from_env({}, demo=True).api_cors_origins, (), "no CORS by default")
        with self.assertRaises(ConfigError) as caught:
            Settings.from_env({"API_CORS_ORIGINS": "* tools.example.com https://a.example.com/path https://*.example.com",
                               "API_RATE_PER_MINUTE": "0", "API_ENABLED": "maybe", "API_MAX_OPEN_FILES": "-1"}, demo=True)
        text = str(caught.exception)
        for part in ("'*' is not allowed", "'tools.example.com'", "a.example.com/path", "API_RATE_PER_MINUTE",
                     "API_ENABLED", "API_MAX_OPEN_FILES"):
            self.assertIn(part, text)

    def test_demo_needs_nothing(self):
        s = Settings.from_env({}, demo=True)
        self.assertEqual((s.host, s.demo), ("127.0.0.1", True))

    def test_env_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text("# c\nA=1\nexport B='x # y'\nC=\"q\"\nD=v # note\nE=\nbroken\n", encoding="utf-8")
            self.assertEqual(load_env_file(path), {"A": "1", "B": "x # y", "C": "q", "D": "v", "E": ""})


class MaskTest(unittest.TestCase):
    def test_secrets_are_hidden(self):
        for text, gone in (
                ("mongodb+srv://user:pa55w0rd@host.net/x", "pa55w0rd"),
                ("token 123456789:" + "Q" * 35 + " ok", "QQQQ"),
                ('--add-header "Authorization: Bearer abc.def"', "abc.def"), ("Cookie: sid=12345; b=2", "12345"),
                ("X-Auth-Token: zzz", "zzz"), ("--password 'p w' x", "p w"), ("https://u:p@h/x", "u:p"),
                ("key tbk_" + "Ab-_9" * 9 + " in a line", "Ab-_9Ab"), ("X-API-Key: tbk_short", "tbk_short")):
            self.assertNotIn(gone, mask(text), text)
        self.assertEqual(mask("https://cdn/x.m3u8?token=keep"), "https://cdn/x.m3u8?token=keep")
        self.assertNotIn("s3cr3t-value", Masker(["s3cr3t-value"])("a s3cr3t-value b"))
        self.assertEqual(mask(""), "")

    def test_log_is_masked_and_numbered(self):
        with tempfile.TemporaryDirectory() as folder:
            root, before = logging.getLogger(), logging.getLogger().handlers[:]
            system = LogSystem(Path(folder), "INFO", Masker(["hunter22"]))
            try:
                log = logging.getLogger("telebatch.test")
                log.info("password is %s", "hunter22")
                try:
                    raise ValueError("boom hunter22")
                except ValueError:
                    log.exception("failed")
                time.sleep(0.2)
            finally:
                system.stop()
                root.handlers[:] = before
            text = system.path.read_text(encoding="utf-8")
            self.assertNotIn("hunter22", text)
            self.assertIn("Traceback", text)
            entries = system.ring.since(0)
            self.assertEqual([e["n"] for e in entries], [1, 2])
            self.assertEqual((entries[0]["src"], system.ring.since(1)[0]["level"]), ("test", "ERROR"))


class SmallTest(unittest.TestCase):
    def test_caches_are_bounded(self):
        lru = LRU(3)
        for i in range(10):
            lru.put(i, i)
            lru.get(0)
        self.assertLessEqual(len(lru), 3)
        ttl = TTLCache(0.02, 2)
        ttl.put("a", 1)
        self.assertEqual(ttl.get("a"), 1)
        time.sleep(0.05)
        self.assertIsNone(ttl.get("a"))

    def test_text(self):
        self.assertEqual(safe_name('a/b:c*?"<>|\n.. '), "a b c")
        self.assertEqual(safe_name("..."), "file")
        self.assertEqual(safe_name("भारत: भाग 1"), "भारत भाग 1")
        self.assertEqual((human_size(0), human_size(1536), human_size(5 * 1024**4)), ("0 B", "1.5 KB", "5.0 TB"))
        self.assertEqual((human_time(5), human_time(3700), human_time(90000)), ("5s", "1h 1m", "1d 1h"))
        self.assertEqual(bar(50, 4), "▰▰▱▱")
