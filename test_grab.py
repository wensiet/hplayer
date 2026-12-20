"""Downloader: switching a slow series download to a fresh CDN link, A/B judged. Run: python3 test_grab.py"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grab  # noqa: E402

OLD, NEW = "https://old.example/1080.mp4", "https://new.example/1080.mp4"


class FasterLinkTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "in"))
        self.g = grab.Grabber(os.path.join(d, "grabs"), os.path.join(d, "in"))
        self.job = grab.Job(self.g, {"key": "k", "url": OLD, "name": "S/S.S01E01.mp4", "meta": {}, "status": "downloading",
                                     "total": 100 * grab.CHUNK, "source": {"embed": "e", "data": "d", "quality": 1080}})
        self.g.jobs["k"] = self.job
        self.g._fresh_url_once = lambda src: (NEW, 1080)
        self.sizes = {NEW: 100 * grab.CHUNK}
        self._orig = grab.remote_size
        grab.remote_size = lambda url, ref: self.sizes.get(url)

    def tearDown(self):
        grab.remote_size = self._orig

    def test_switches_and_remembers_for_judging(self):
        self.g.try_faster(self.job, 1e6)
        self.assertEqual(self.job.url, NEW)
        self.assertEqual(self.job._ab, {"old": OLD, "new": NEW, "bps": 1e6})

    def test_never_mixes_another_file(self):
        self.sizes[NEW] = 99 * grab.CHUNK
        self.g.try_faster(self.job, 1e6)
        self.assertEqual(self.job.url, OLD)

    def test_same_link_does_nothing(self):
        self.g._fresh_url_once = lambda src: (OLD, 1080)
        self.g.try_faster(self.job, 1e6)
        self.assertFalse(getattr(self.job, "_ab", None))


if __name__ == "__main__":
    unittest.main()
