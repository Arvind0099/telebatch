import json
import logging
import tempfile
import time
import unittest
from pathlib import Path

from telebatch.config import ConfigError, Settings, load_env_file
from telebatch.core.batchfile import batch_name, dump_batch, header_line, parse_batch
from telebatch.log import LogSystem
from telebatch.sources.base import Source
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


EXAMPLE = """# exported list
THUMBNAIL: https://example.com/cover.jpg
Intro: https://example.com/intro.mp4
[[Polity batch]]
Class 1: https://example.com/p1.mp4
Class 2: https://example.com/shared.mp4
[[History batch]] Class 1: https://example.com/h1.mp4
Class 3: https://example.com/p3.mp4
[[History batch]]
Class 2: https://example.com/shared.mp4
Again: https://example.com/shared.mp4
[[ ]] X: https://example.com/x
"""


def shape(parsed):
    return [(name, [(i.position, i.title) for i in items]) for name, items in parsed.groups()]


class MultiBatchTest(unittest.TestCase):
    def test_headers_number_each_batch(self):
        got = parse_batch(EXAMPLE, default="My file")
        self.assertEqual(shape(got), [
            ("My file", [(1, "Intro")]),
            ("Polity batch", [(1, "Class 1"), (2, "Class 2"), (3, "Class 3")]),
            ("History batch", [(1, "Class 1"), (2, "Class 2")])])
        self.assertEqual((len(got.items), got.unique, got.shared, got.duplicates), (6, 5, 1, 1))
        self.assertNotIn("https://example.com/cover.jpg", [i.url for i in got.items], "THUMBNAIL: is no file")
        [problem] = got.problems
        self.assertEqual((problem.line, problem.reason, problem.where()), (12, "empty batch name in [[ ]]", "Line 12"))
        self.assertEqual(str(problem), "line 12: empty batch name in [[ ]]")

    def test_header_rules(self):
        text = ("[[Polity]]\nA: https://e.com/1\n[[ ]]\nB: https://e.com/2\n[[polity]] # again\nC: https://e.com/3\n"
                "thumbnail: https://e.com/t.jpg\n[[Other]] THUMBNAIL: https://e.com/t2.jpg\n[[  Other\tone ]]D: https://e.com/4")
        got = parse_batch(text, default="Home")
        self.assertEqual(shape(got), [("Polity", [(1, "A"), (2, "B"), (3, "C")]), ("Other one", [(1, "D")])],
                         "an empty name keeps the batch, a repeated one continues, case does not matter")
        self.assertEqual([p.line for p in got.problems], [3])
        # A header with nothing under it makes no batch; the typed default joins a header of its name.
        self.assertEqual(shape(parse_batch("[[Empty]]\n[[home]]\nA: https://e.com/1\n", default="Home")),
                         [("home", [(1, "A")])])
        merged = parse_batch("A: https://e.com/1\n[[home]]\nB: https://e.com/2\nA2: https://e.com/1", default="Home")
        self.assertEqual((shape(merged), merged.duplicates), ([("Home", [(1, "A"), (2, "B")])], 1))
        # Line numbers are the editor's, whatever the line ends.
        self.assertEqual(parse_batch("A: https://e.com/1\r\nnope\rB: https://e.com/2\n\x0cC").problems[0].line, 2)

    def test_txt_starting_with_brackets_is_not_json(self):
        got = parse_batch("[[Physics]]\nA: https://e.com/a\n")
        self.assertEqual((got.format, shape(got)), ("txt", [("Physics", [(1, "A")])]))
        self.assertEqual(parse_batch("[[Physics]]\nA: https://e.com/a\n", "x.json").error[:24], "This is not valid JSON (")
        self.assertEqual(parse_batch("{nope", kind="json").items, [])
        self.assertTrue(parse_batch("{nope", kind="json").error)
        self.assertEqual(len(parse_batch("{nope https://e.com/a").items), 1, "not JSON after all: read as lines")

    def test_json_batches(self):
        data = {"Polity batch": {"Class 1": "https://e.com/p1.mp4", "Class 2": ["https://e.com/shared.mp4", "ignored"]},
                "History batch": {"Class 1": {"url": "https://e.com/h1.mp4"}, "Class 2": "https://e.com/shared.mp4",
                                  "Inner": {"Deeper": "https://e.com/x"}},
                "Loose notes": "https://e.com/n.pdf", "Listed": [{"title": "L1", "link": "https://e.com/l1"}],
                "Broken": 5}
        got = parse_batch(json.dumps(data), "x.json", default="Default")
        self.assertEqual(shape(got), [("Polity batch", [(1, "Class 1"), (2, "Class 2")]),
                                      ("History batch", [(1, "Class 1"), (2, "Class 2")]),
                                      ("Default", [(1, "Loose notes")]), ("Listed", [(1, "L1")])])
        self.assertEqual((got.format, got.shared), ("json", 1))
        self.assertEqual([(p.line, p.reason, p.where()) for p in got.problems],
                         [(5, "batches can't be nested", "Entry 5"), (8, "no link", "Entry 8")])
        listed = parse_batch(json.dumps(["https://e.com/a", {"title": "B", "url": "https://e.com/b", "batch": "Two"},
                                         {"name": "C", "url": "https://e.com/c"}, 7]), default="One")
        self.assertEqual(shape(listed), [("One", [(1, "a"), (2, "C")]), ("Two", [(1, "B")])])
        self.assertEqual(listed.problems[0].line, 4)
        self.assertEqual(parse_batch(json.dumps({"items": [{"url": "https://e.com/a"}], "name": "Named"})).groups()[0][0],
                         "Named")
        self.assertEqual(parse_batch(json.dumps({" ": {"A": "https://e.com/a"}})).problems[0].reason, "empty batch name")
        self.assertEqual(str(parse_batch("5", "x.json").problems[0]), "expected a list or an object")
        links = parse_batch(json.dumps({"Plain": ["https://e.com/1", "https://e.com/2"], "One": ["https://e.com/3", "k", 1],
                                        "Box": {"Inner": ["https://e.com/4", "https://e.com/5"]}}), default="D")
        self.assertEqual(shape(links), [("Plain", [(1, "1"), (2, "2")]), ("D", [(1, "One")])],
                         "a list of links is a batch; a link with anything else is one file")
        self.assertEqual(links.problems[0].reason, "batches can't be nested")

    def test_same_file_by_identity(self):
        class Signed(Source):
            name = "signed"

            def score(self, url):
                return 50

            async def fetch(self, ctx):
                raise NotImplementedError
        source = Signed()
        text = ("A: https://cdn.e.com/v.mp4?token=1&expires=2\nB: https://cdn.e.com/v.mp4?token=3&expires=4\n"
                "[[Other]] C: https://CDN.e.com/v.mp4?token=5")
        got = parse_batch(text, default="One", key=source.file_id)
        self.assertEqual((shape(got), got.duplicates, got.shared), ([("One", [(1, "A")]), ("Other", [(1, "C")])], 1, 1))
        self.assertEqual(len(parse_batch(text, default="One").items), 3, "without a key only the same text is the same")

        def broken(url):
            raise RuntimeError("a plugin bug")
        self.assertEqual(len(parse_batch(text, key=broken).items), 3, "a failing key never breaks reading")

    def test_limit_counts_every_batch_and_secrets_stay_hidden(self):
        text = "\n".join(f"[[B{i % 3}]] T{i}: https://e.com/{i}" for i in range(10))
        got = parse_batch(text, limit=4)
        self.assertEqual((len(got.items), [str(p) for p in got.problems]), (4, ["only the first 4 links are used (limit)"]))
        key = "A1b2" * 40
        bad = parse_batch(f"Lesson&{key}\nX: https://user:hunter2@e.com/a b c\nAuthorization: Bearer abcdef")
        shown = " ".join(p.text for p in bad.problems)
        self.assertNotIn(key, shown)
        self.assertNotIn("abcdef", shown)
        self.assertIn("<hidden>", shown)
        long = parse_batch("x" * 2000)
        self.assertLessEqual(len(long.problems[0].text), 300)

    def test_dump_round_trip_with_headers(self):
        got = parse_batch(EXAMPLE, default="My file")
        text = dump_batch([(i.title, i.url, i.batch) for i in got.items])
        self.assertTrue(text.startswith("[[My file]]\n"))
        again = parse_batch(text, default="Somewhere else")
        self.assertEqual(shape(again), shape(got))
        odd = [("[[x]] y", "https://e.com/1", "a]"), ("THUMBNAIL: cover", "https://e.com/2", "x]]y"),
               ("# not a comment https://e.com/z", "https://e.com/3", "a]")]
        back = parse_batch(dump_batch(odd))
        self.assertEqual([(i.batch, i.url) for i in back.items],
                         [("a]", "https://e.com/1"), ("a]", "https://e.com/3"), ("x] ]y", "https://e.com/2")])
        self.assertEqual(back.problems, [])
        self.assertEqual(header_line(""), "[[Untitled batch]]")
        self.assertEqual(dump_batch([("A", "https://e.com/a", "Only")]), "A: https://e.com/a\n", "one batch: no header")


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
