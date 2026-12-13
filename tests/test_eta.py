"""The time left: pure code, with made-up clocks. And the stages of a file."""
import re
import unittest
from pathlib import Path

from telebatch.core.eta import Pace, batch_eta
from telebatch.core.models import STAGES, Job, Lane, Outcome, Run, State, stage_of


def paces():
    return {Lane.HEAVY: Pace(), Lane.LIGHT: Pace()}


def at(p, now, videos, work=(0.0, 0.0), docs=0, docs_work=(0.0, 0.0)):
    return batch_eta(p, {Lane.HEAVY: videos, Lane.LIGHT: docs}, {Lane.HEAVY: work, Lane.LIGHT: docs_work}, now)


class EtaTest(unittest.TestCase):
    def test_nothing_moved_is_unknown(self):
        p = paces()
        self.assertEqual(at(p, 0, 0), (0, False))
        self.assertEqual(at(p, 0, 28), (None, True))

    def test_known_within_a_minute_from_parts_of_files(self):
        p = paces()
        for t in range(0, 70, 5):  # two downloads of 300 s each, neither done
            eta, rough = at(p, 1000 + t, 28, (2 * t / 300, 0.0))
            self.assertEqual(eta is None, t < 45, (t, eta))
        self.assertTrue(rough)
        self.assertLess(abs(eta - (28 - 130 / 300) * 150), 5)  # 2 files every 300 s

    def test_one_file_a_minute_stuck_and_faster(self):
        p = paces()
        for i in range(10):
            p[Lane.HEAVY].left_queue(1, 1)
            eta, rough = at(p, 60 * i, 20 - i)
            self.assertEqual(rough, i < 2, "an early estimate until three uploads")
        self.assertEqual(eta, 11 * 60)
        self.assertGreater(at(p, 540 + 900, 11)[0], 15 * 60, "stuck: the time left grows")
        for i in range(400):  # faster now: it follows the current pace
            p[Lane.HEAVY].left_queue(1, 1)
            eta, _ = at(p, 2000 + 10 * i, 500 - i)
        self.assertLess(abs(eta - 101 * 10), 40)
        rates = (p[Lane.HEAVY]._down, p[Lane.HEAVY]._up)
        self.assertTrue(all(len(r._samples) < 100 for r in rates), "bounded however often it is asked")

    def test_slower_uploads_decide(self):
        p = paces()
        for i in range(1, 11):
            p[Lane.HEAVY].left_queue(1, 1)
            eta, _ = at(p, 100 * i, 50 - i, (min(50 - i, 5.0 * i), 0.0))
        self.assertEqual(eta, 40 * 100)
        for i in range(11, 16):  # everything is downloaded: the uploads alone
            p[Lane.HEAVY].left_queue(1, 1)
            eta, _ = at(p, 100 * i, 50 - i, (50 - i, 0.0))
        self.assertEqual(eta, 35 * 100)

    def test_dead_links_are_no_progress(self):
        p = paces()
        at(p, 0, 30, (.2, 0.0))
        for i in range(20):
            p[Lane.HEAVY].left_queue(0.0, 0.0)
            eta, _ = at(p, 2 * i, 30 - i, (.2, 0.0))
        self.assertIsNone(eta)

    def test_documents_cannot_stand_in_for_videos(self):
        p = paces()
        for i in range(6):
            p[Lane.LIGHT].left_queue(1, 1)
            self.assertIsNone(at(p, 10 * i, 5, docs=50 - i)[0])
        for i in range(6, 14):
            p[Lane.LIGHT].left_queue(1, 1)
            eta, _ = at(p, 10 * i, 5, (.01 * (i - 5), 0.0), docs=50 - i)
        self.assertGreater(eta, 3000, "the slowest lane decides")
        self.assertLess(at(p, 140, 0, docs=37)[0], 500)

    def test_work_at_the_first_look_is_not_credited(self):
        p = paces()
        for t in range(0, 70, 10):  # first seen in the middle of a download
            eta, _ = at(p, t, 10, (5 + .01 * t, 0.0))
        self.assertLess(abs(eta - (5 - .6) / .01), 2)

    def test_plain_lane_names_work_too(self):
        p = {"heavy": Pace(), "light": Pace()}
        self.assertEqual(batch_eta(p, {"heavy": 3}, {}, 0), (None, True))


class WorkTest(unittest.TestCase):
    def job(self, lane=Lane.HEAVY):
        return Job(1, "b", "B", 1, "T", "http://x", "f", "720", lane)

    def test_work_follows_the_state_and_never_goes_back(self):
        job = self.job()
        self.assertEqual(job.work_done(), (0.0, 0.0))
        job.state = State.DOWNLOADING
        job.progress.start("Downloading", stage="downloading")
        job.progress.set(40)
        self.assertEqual(job.work_done(), (0.4, 0.0))
        job.progress.start("Retrying", stage="retrying")  # a retry starts the tool at 0 again
        self.assertEqual(job.work_done(), (0.4, 0.0))
        job.progress.set(250)
        self.assertEqual(job.work_done(), (1.0, 0.0), "clamped")
        job.state = State.READY
        self.assertEqual(job.work_done(), (1.0, 0.0))
        job.state = State.UPLOADING
        job.progress.start("Uploading Part 2/4", stage="uploading", part=2, parts=4)
        job.progress.set(50)
        self.assertEqual(job.work_done(), (1.0, 0.375), "1.5 parts of 4")
        job.progress.start("Splitting", stage="processing")  # no part: up computes to 0
        self.assertEqual(job.work_done(), (1.0, 0.375))
        job.progress.start("Uploading")  # a storage that names no parts: one file
        job.progress.set(80)
        self.assertEqual(job.work_done(), (1.0, 0.8))

    def test_run_measures_by_lane(self):
        run = Run(1, "b", "B")
        jobs = [self.job(), self.job(), self.job(Lane.LIGHT)]
        for job in jobs:
            run.jobs[job.id] = job
        jobs[0].state = State.READY
        self.assertEqual(run.left(), {"total": 3, "heavy": 2, "light": 1})
        remaining, work = run.measure(0)
        self.assertEqual((remaining[Lane.HEAVY], remaining[Lane.LIGHT]), (2, 1))
        self.assertEqual(work[Lane.HEAVY], (1.0, 0.0))
        self.assertEqual((run.eta_s, run.eta_rough, run.eta()), (None, True, 0.0))
        run.jobs.clear()
        run.measure(1)
        self.assertEqual((run.eta_s, run.eta_rough), (0, False))


class StageTest(unittest.TestCase):
    """stage_of is the one place that decides a file's stage: the dashboard,
    shared pages and the bot's card all show what it says."""

    def job(self, state, phase="", stage="", done=0, percent=0.0):
        job = Job(1, "b", "B", 1, "T", "http://x", "f", "720", Lane.HEAVY)
        job.state = state
        job.progress.start(phase, stage=stage)
        job.progress.done, job.progress.percent = done, percent
        return job

    def test_a_named_stage_wins_while_it_runs(self):
        for stage in STAGES[1:]:
            self.assertEqual(stage_of(self.job(State.DOWNLOADING, "x", stage)), stage)
        self.assertEqual(stage_of(self.job(State.UPLOADING, "Waiting 7s", "retrying")), "retrying")

    def test_the_state_comes_first(self):
        self.assertEqual(stage_of(self.job(State.QUEUED, "Waiting — a site refuses the server", "downloading")), "queued")
        self.assertEqual(stage_of(self.job(State.READY, "Waiting for upload")), "waiting")
        done = self.job(State.DONE)
        done.outcome = Outcome.FAILED
        self.assertEqual(stage_of(done), "failed")

    def test_a_source_that_names_none(self):
        cases = [
            (State.DOWNLOADING, "Downloading", 0, 0.0, "preparing"),
            (State.DOWNLOADING, "Downloading", 100, 0.0, "downloading"),
            (State.DOWNLOADING, "fetching", 0, 3.0, "downloading"),
            (State.DOWNLOADING, "Retrying", 0, 0.0, "retrying"),
            (State.DOWNLOADING, "Merging", 50, 90.0, "processing"),
            (State.UPLOADING, "Splitting", 0, 0.0, "processing"),
            (State.UPLOADING, "Waiting 12s", 0, 0.0, "retrying"),
            (State.UPLOADING, "Uploading", 0, 0.0, "uploading"),
        ]
        for state, phase, done, percent, stage in cases:
            self.assertEqual(stage_of(self.job(state, phase, done=done, percent=percent)), stage, phase)

    def test_one_list_for_every_side(self):
        from telebatch.web import share, sharepage
        self.assertIs(sharepage.STAGES, STAGES)
        self.assertEqual(set(share.STAGE_LABEL), set(STAGES))
        self.assertEqual(share.job_stage(self.job(State.UPLOADING, "Uploading", "uploading")), "uploading")
        ended = self.job(State.DONE)
        ended.outcome = Outcome.UPLOADED
        self.assertEqual(share.job_stage(ended), "queued", "a file that ended meanwhile is no stage")
        script = (Path(share.__file__).parent / "static" / "js" / "core.js").read_text(encoding="utf-8")
        listed = re.search(r"export const STAGES = \[([^\]]*)\]", script).group(1)
        self.assertEqual(tuple(re.findall(r"'([a-z]+)'", listed)), STAGES, "core.js lists the same stages")
