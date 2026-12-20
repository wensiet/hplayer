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
        self.fresh = [NEW]
        grab.playlist.resolve = lambda embed, data: self.fresh.pop(0).rsplit("/", 1)[0] if self.fresh else "https://none"
        self.sizes = {NEW: 100 * grab.CHUNK}
        self._orig_resolve = grab.playlist.resolve
        self._orig = grab.remote_size
        grab.remote_size = lambda url, ref: self.sizes.get(url)

    def tearDown(self):
        grab.remote_size = self._orig
        grab.playlist.resolve = self._orig_resolve

    def test_same_quality_only(self):
        self.fresh = ["https://n.example/hls.m3u8"]            # the player's answer: a directory of qualities
        self.sizes["https://n.example/1080.mp4"] = 100 * grab.CHUNK
        self.g.try_faster(self.job, 1e6)
        self.assertEqual(self.job.url, "https://n.example/1080.mp4")   # 1080 like the download, not a fallback

    def test_switches_and_remembers_for_judging(self):
        self.g.try_faster(self.job, 1e6)
        self.assertEqual(self.job.url, NEW)
        self.assertEqual(self.job._ab, {"old": OLD, "new": NEW, "bps": 1e6})

    def test_never_mixes_another_file(self):
        self.sizes[NEW] = 99 * grab.CHUNK
        self.g.try_faster(self.job, 1e6)
        self.assertEqual(self.job.url, OLD)

    def test_asks_again_for_the_same_file(self):
        self.fresh = ["https://a.example/1080.mp4", "https://b.example/1080.mp4", NEW]
        self.sizes.update({"https://a.example/1080.mp4": 50 * grab.CHUNK, "https://b.example/1080.mp4": None})
        self.g.try_faster(self.job, 1e6)
        self.assertEqual(self.job.url, NEW)          # the third answer was the same encode

    def test_same_link_does_nothing(self):
        self.fresh = [OLD]
        self.g.try_faster(self.job, 1e6)
        self.assertFalse(getattr(self.job, "_ab", None))


if __name__ == "__main__":
    unittest.main()
