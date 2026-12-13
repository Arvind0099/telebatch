"""Kinds of failure for the reasons TeleBatch itself writes (core/failkinds.py,
also tested with the dashboard in test_dashboard.py)."""
import sqlite3
import unittest

from telebatch.core.failkinds import KINDS, LABELS, failure_kind, label, register
from telebatch.sources import ytdlp

CASES = {
    # yt-dlp (sources/ytdlp.py _REASONS)
    "this link is not supported": "unsupported",
    "the server refused access (403)": "blocked",
    "the video does not exist (404)": "missing",
    "the video is private": "signin",
    "the video is unavailable": "missing",
    "the site wants a sign-in (the owner can set /cookies)": "signin",
    "the video is DRM-protected, which is not supported": "unsupported",
    "no playable video was found": "missing",
    "that quality is not available": "missing",
    "the server's disk is full": "limits",
    "the page could not be opened": "network",
    "ffmpeg is missing on the server": "other",
    "a piece of the video is missing on the server": "missing",
    "the stream data is invalid or encrypted": "other",
    # plain links (sources/direct.py, utils/net.py)
    "the connection kept breaking": "network",
    "the server sent an empty file": "network",
    "the server answered 404 Not Found": "missing",
    "the server answered 403 Forbidden": "blocked",
    "the server answered 410 Gone": "blocked",
    "the server answered 401 Unauthorized": "blocked",
    "the server answered 503 Service Unavailable": "network",
    "the link opens a web page, not a file": "unsupported",
    "could not connect to the server": "network",
    "links to private networks are not allowed": "unsupported",
    "unsupported link type: ftp": "unsupported",
    "the link has no host": "unsupported",
    "cannot resolve example.invalid: Name or service not known": "network",
    "not a valid link": "unsupported",
    "too many redirects": "unsupported",
    "larger than the limit of 50 MB": "limits",
    # the scheduler and the tools around it
    "no source can handle this link": "unsupported",
    "finished, but produced no file": "other",
    "interrupted by 2 crashes in a row": "restart",
    "took longer than 180 minutes": "network",
    "no progress for 300s": "network",
    "timed out": "network",
    "KeyError: 'url'": "other",
    "": "other",
}


class FailKindTest(unittest.TestCase):
    def test_telebatch_reasons(self):
        for reason, kind in CASES.items():
            self.assertEqual(failure_kind(reason, "download"), kind, reason)

    def test_every_ytdlp_reason_has_a_kind(self):
        for _, reason in ytdlp._REASONS:
            self.assertIn(reason, CASES, "add the new reason to CASES")

    def test_youtube_reasons(self):
        self.assertEqual(failure_kind(ytdlp.REJECTED_REASON, "download"), "signin")
        self.assertEqual(failure_kind(ytdlp.SIGN_IN_REASON, "download"), "signin")
        self.assertEqual(failure_kind(ytdlp.REFUSED_REASON, "download"), "blocked")

    def test_upload_stage_is_always_upload(self):
        self.assertEqual(failure_kind("the server refused access (403)", "upload"), "upload")
        self.assertEqual(failure_kind("too big for Telegram and could not be split", "upload"), "upload")
        self.assertEqual(failure_kind(None, None), "other")
        self.assertEqual(failure_kind("interrupted by 3 crashes in a row", "resume"), "restart")

    def test_at_most_eight_kinds_and_other(self):
        self.assertEqual(KINDS[-1], "other")
        self.assertLessEqual(len(KINDS), 9)
        self.assertEqual(set(KINDS), set(LABELS))
        self.assertTrue(set(CASES.values()) <= set(KINDS))
        self.assertEqual(label("blocked"), "Refused or expired")

    def test_as_an_sqlite_function(self):
        with sqlite3.connect(":memory:") as c:
            register(c)
            c.execute("CREATE TABLE failures (reason TEXT, stage TEXT)")
            c.executemany("INSERT INTO failures VALUES (?, ?)",
                          [("timed out", "download"), ("timed out", "upload"), ("no progress for 9s", "download")])
            rows = c.execute("SELECT failure_kind(reason, stage) AS k, COUNT(*) FROM failures GROUP BY k ORDER BY k")
            self.assertEqual(rows.fetchall(), [("network", 2), ("upload", 1)])
