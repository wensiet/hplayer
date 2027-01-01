"""Downloader: switching a slow series download to a fresh CDN link, A/B judged. Run: python3 test_grab.py"""

import io
import os
import socket
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grab  # noqa: E402

OLD, NEW = "https://old.example/1080.mp4", "https://new.example/1080.mp4"


class SubtitlesTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.g = grab.Grabber(os.path.join(self.d, "grabs"), os.path.join(self.d, "in"))
        os.makedirs(os.path.join(self.d, "in"))
        self.film = os.path.join(self.d, "in", "Film.mp4")

    def put(self, *names):
        for n in names:
            open(os.path.join(self.d, "in", n), "w").close()

    def titles(self):
        return [t for t, _p in grab.sub_files(self.film)]

    def test_which_files_belong_to_a_video(self):
        self.put("Film.mp4", "Film.English.vtt", "Film.Русский.vtt", "Film.srt", "Film [2].mp4", "Film [2].srt",
                 "Film.Two.mp4", "Film.Two.srt", "Film.json")
        self.assertEqual(self.titles(), ["", "Русский", "English"])
        grab.remove_downloaded_subs(self.film)
        self.assertEqual(self.titles(), [""])                       # the viewer's own file stays
        self.assertTrue(os.path.exists(os.path.join(self.d, "in", "Film.Two.srt")))

    def fetch(self, voice, status="downloading"):
        job = grab.Job(self.g, {"key": "k", "url": OLD, "name": "Film.mp4", "status": status,
                                "meta": {"embed": "e", "voice": voice}})
        voices = {"voices": [{"title": "Dub", "data": "dub"}, {"title": "Original", "data": "orig"}]}
        subs = lambda e, data, c: [{"title": "En/../glish", "url": "https://c/en"}, {"title": "Bad", "url": "https://c/bad"},
                                   {"title": "File", "url": "file:///etc/hosts"}] if data == "orig" else []
        body = lambda req, timeout: io.BytesIO({"https://c/en": b"WEBVTT\n\n00:01.000 --> 00:02.000\nHi\n"}.get(req.full_url, b"<html>"))
        with mock.patch.object(grab.playlist, "fetch", return_value=voices), \
             mock.patch.object(grab.playlist, "subtitles", subs), mock.patch.object(grab._public, "open", body), \
             mock.patch.object(grab.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]):
            self.g._fetch_subs(job, tries=1)

    def test_downloaded_next_to_the_film(self):
        self.fetch("Original")
        self.assertEqual([os.path.basename(p) for _t, p in grab.sub_files(self.film)], ["Film.En glish.vtt"])

    def test_only_public_addresses(self):
        def dns(host, port, **kw):
            return [(2, 1, 6, "", (ip, port)) for ip in {"cdn": ["8.8.8.8"], "mixed": ["8.8.8.8", "10.0.0.1"]}.get(host, [host])]
        with mock.patch.object(grab.socket, "getaddrinfo", dns):
            for url in ("https://cdn/a.vtt", "http://cdn:8000/a.vtt"):
                self.assertTrue(grab.public_url(url), url)
            for url in ("http://127.0.0.1:8080/x", "http://192.168.1.1/", "http://[::1]/", "http://169.254.1.1/", "http://mixed/",
                        "file:///etc/hosts", "http://cdn:port/", "http://"):
                self.assertFalse(grab.public_url(url), url)
            req = grab.urllib.request.Request("https://cdn/a.vtt")
            go = lambda to: grab._PublicRedirects().redirect_request(req, None, 302, "", {}, to)
            self.assertEqual(go("https://cdn/b.vtt").full_url, "https://cdn/b.vtt")
            self.assertRaises(grab.urllib.error.HTTPError, go, "http://192.168.1.1/")

    def test_the_address_connected_to_is_checked(self):
        """The name was public when checked and is this Mac when connected to: no request is sent."""
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)
        with self.assertRaisesRegex(OSError, "not at a public address"):
            grab._public.open("http://127.0.0.1:%d/" % srv.getsockname()[1], timeout=5)
        conn, _ = srv.accept()
        conn.settimeout(5)
        self.assertEqual(conn.recv(100), b"")
        conn.close()

    def test_video_requests_stay_on_the_internet_too(self):
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)
        url = "http://127.0.0.1:%d/v.mp4" % srv.getsockname()[1]
        for referer in (None, "https://site.example/film"):
            with self.assertRaisesRegex(OSError, "not at a public address"):
                grab._request(url, referer, 0, 0, 5)
            self.assertIsNone(grab.remote_size(url, referer))
        for bad in ("file:///etc/hosts", "ftp://site.example/a.mp4"):
            with self.assertRaises(OSError):
                grab.public_open(bad)

    def test_a_cdn_that_refuses_origin_is_asked_without_it(self):
        seen = []

        def cdn(code):
            def get(req, timeout=None):
                seen.append((req.get_header("Origin"), req.get_header("Referer")))
                if req.get_header("Origin"):
                    raise grab.urllib.error.HTTPError(req.full_url, code, "", {}, io.BytesIO())
                return "ok"
            return mock.patch.object(grab, "public_open", get)
        page = "https://site.example/film"
        with cdn(400):
            self.assertEqual(grab._request("https://cdn/a.mp4", page, 0, 0), "ok")
        self.assertEqual(seen, [("https://site.example", page), (None, page)])
        with cdn(403), self.assertRaises(grab.urllib.error.HTTPError):   # an expired link is not asked twice
            grab._request("https://cdn/a.mp4", page, 0, 0)
        self.assertEqual(len(seen), 3)

    def test_own_device_only_from_its_own_page(self):
        own = grab._own_device
        for host in ("192.168.1.5:8096", "nas.local", "nas", "[fe80::1]"):
            self.assertTrue(own("http://%s/v.mp4" % host, "http://%s/web" % host), host)
            self.assertFalse(own("http://%s/v.mp4" % host, "https://site.example/"), host)
            self.assertFalse(own("http://%s/v.mp4" % host, None), host)
        self.assertFalse(own("http://site.example/v.mp4", "http://site.example/"))   # its name may point anywhere

    def test_with_a_proxy_the_names_are_checked(self):
        opener = mock.Mock()
        with mock.patch.object(grab.urllib.request, "getproxies", return_value={"https": "http://proxy:1"}), \
             mock.patch.object(grab.urllib.request, "proxy_bypass", return_value=False), \
             mock.patch.object(grab.urllib.request, "build_opener", return_value=opener), \
             mock.patch.object(grab, "public_url", side_effect=lambda u: "cdn" in u):
            grab.public_open("https://cdn/a.mp4")
            self.assertEqual(opener.open.call_count, 1)
            with self.assertRaises(OSError):
                grab.public_open("https://192.168.1.1/a.mp4")
            self.assertEqual(opener.open.call_count, 1)

    def test_none_for_an_unknown_voice_or_a_cancelled_download(self):
        self.fetch("Another cut")
        self.fetch("Original", status="cancelled")
        self.assertEqual(self.titles(), [])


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


class KeyTest(unittest.TestCase):
    def test_token_does_not_change_the_key(self):   # every fresh link carries a new token
        a = "https://cdn1.example/9cc8924bdabc1e8be8bb992d6f7fc08a:2026122110:LzJN==/4/3/6/f3oar.mp4"
        b = "https://cdn2.example/e4f2b83ad06d80afaec0dc2d82db0a90:2026122111:QmFy==/4/3/6/f3oar.mp4"
        c = "https://cdn1.example/e4f2b83ad06d80afaec0dc2d82db0a90:2026122111/4/3/6/f3oar.mp4"
        self.assertEqual(grab.key_for(a), grab.key_for(b))
        self.assertEqual(grab.key_for(a), grab.key_for(c))
        self.assertNotEqual(grab.key_for(a), grab.key_for(a.replace("f3oar", "zzzzz")))


class OneDownloadPerEpisode(unittest.TestCase):
    def test_parallel_requests_start_one_job(self):
        import threading, time, types
        import series
        with tempfile.TemporaryDirectory() as d:
            added = []

            def add(url, ref, meta, source=None):
                added.append(url)
                return types.SimpleNamespace(status="downloading", name=grab.series_rel("Show", 1, 1)), True

            def fresh(src):
                time.sleep(0.2)   # a slow CDN while the link is picked
                return "https://c.example/%d.mp4" % len(added), 1080

            grabs = types.SimpleNamespace(on_stale=None, jobs={}, lock=threading.Lock(), queue=[], add=add, _fresh_url=fresh)
            S = series.Series(os.path.join(d, "s.json"), d, grabs)
            S.subs = [{"id": "1", "name": "Show", "embed": "x", "seasons": [
                {"season": 1, "episodes": [{"episode": 1, "title": "E1", "voices": [{"title": "V", "data": "d"}]}]}]}]
            grabs.add = lambda *a, **k: (grabs.jobs.setdefault("k", add(*a, **k)[0]), True)
            ts = [threading.Thread(target=lambda: self.assertRaises(ValueError, S.ensure, "Show/Show.S01E01.mp4", 0.3))
                  for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertEqual(len(added), 1)


class Prefetch(unittest.TestCase):
    def make(self, d):
        import threading, types
        import series
        grabs = types.SimpleNamespace(on_stale=None, jobs={}, lock=threading.Lock(), queue=[], calls=[])
        grabs.enqueue = lambda *a, **k: grabs.calls.append((a, k)) or 1
        S = series.Series(os.path.join(d, "s.json"), d, grabs)
        S.subs = [{"id": "1", "name": "Show", "embed": "x", "quality": 1080, "cookie": "c=1", "seasons": [
            {"season": 1, "episodes": [{"episode": n, "title": "E%d" % n, "voices": [{"title": "V", "data": "d%d" % n}]}
                                       for n in (1, 2)]},
            {"season": 2, "episodes": [{"episode": 1, "title": "S2E1", "voices": [{"title": "V", "data": "s2"}]}]}]}]
        return S, grabs

    def test_next_episode_once(self):
        with tempfile.TemporaryDirectory() as d:
            S, grabs = self.make(d)
            for _ in range(3):   # the TV reports progress every few seconds
                S.prefetch_next("Show/Show.S01E02.mp4")
            self.assertEqual(len(grabs.calls), 1)
            (a, k) = grabs.calls[0]
            self.assertEqual((a[4][0]["season"], a[4][0]["episode"], a[4][0]["data"], k["cookie"]), (2, 1, "s2", "c=1"))
            S.prefetch_next("Show/Show.S02E01.mp4")   # the last one: nothing after it
            S.prefetch_next("Film.mp4")              # not a series episode
            self.assertEqual(len(grabs.calls), 1)

    def test_enqueue_redownloads_what_retention_removed(self):
        import types
        with tempfile.TemporaryDirectory() as d:
            g = grab.Grabber.__new__(grab.Grabber)
            g.lock, g.queue, g.inputs, g.dir = __import__("threading").Lock(), [], d, d
            g.wake = types.SimpleNamespace(set=lambda: None)
            g._save_queue = lambda: None
            g.jobs = {"k": types.SimpleNamespace(status="done", meta={"series": "Show", "season": 1, "episode": 1})}
            self.assertEqual(g.enqueue("x", None, "Show", 1080, [{"season": 1, "episode": 1, "data": "d"}]), 1)
            g.jobs["k"].status = "downloading"
            self.assertEqual(g.enqueue("x", None, "Show", 1080, [{"season": 1, "episode": 1, "data": "d"}]), 0)


class QueueAndSameFile(unittest.TestCase):
    def grabber(self):
        import threading, types
        g = grab.Grabber.__new__(grab.Grabber)
        g.lock, g.queue, g.jobs, g.queue_note = threading.Lock(), [], {}, None
        g.wake = types.SimpleNamespace(set=lambda: None)
        g._save_queue = lambda: None
        g.added = []
        g.add = lambda url, ref, meta, poster=None, source=None: g.added.append(meta["episode"])
        g._fresh_url = lambda q: ("https://c.example/%d.mp4" % q["episode"], 1080)
        return g, types

    def test_queue_waits_for_every_running_download(self):
        g, types = self.grabber()
        busy = lambda: types.SimpleNamespace(source={"x": 1}, status="downloading")
        g.add = lambda url, ref, meta, poster=None, source=None: (g.added.append(meta["episode"]),
                                                                 g.jobs.__setitem__(url, busy()))
        g.queue = [{"series": "S", "season": 1, "episode": n} for n in (1, 2, 3, 4)]
        film = types.SimpleNamespace(source=None, status="downloading")   # a film from the extension counts too
        g.jobs = {"watched": busy(), "film": film, "stuck": types.SimpleNamespace(source={"x": 1}, status="expired")}
        for _ in range(3):
            g._pump()
        self.assertEqual(g.added, [])                     # the episode being watched and the film are still coming in
        g.jobs["watched"].status = g.jobs["film"].status = "done"
        for _ in range(3):
            g._pump()
        self.assertEqual(g.added, [1])                    # one at a time: the next waits for this one (an expired one does not count)
        self.assertEqual(len(g.queue), 3)

    def test_queue_that_got_no_link_says_which_page_to_open(self):
        from unittest import mock
        g, _types = self.grabber()
        g.queue = [{"series": "S", "season": 5, "episode": 1, "quality": 1080, "page": "https://site.example/s.html"}]
        g._fresh_url = mock.Mock(side_effect=ValueError("the player gave no link"))
        with mock.patch.object(grab.time, "sleep"):
            g._pump()
        info = g.queue_info()
        self.assertIn("S05E01", info["note"])
        self.assertEqual(info["page"], "https://site.example/s.html")

    def test_same_file_without_quality_directory(self):
        from unittest import mock
        g, types = self.grabber()
        job = types.SimpleNamespace(source={"embed": "e", "data": {"id": 1}, "quality": 1080, "cookie": "c"},
                                    referer=None, url="https://old.example/h:1:t/4/3/abcde.mp4", total=100)
        links = ["https://new.example/h:2:t/4/3/zzzzz.mp4", "https://new.example/h:2:t/4/3/abcde.mp4"]

        def mp4_url(embed, data, quality, size_of, cookie=None):
            self.assertEqual(cookie, "c")
            return next((u, 1080) for u in links if size_of(u))

        with mock.patch.object(grab.playlist, "resolve", side_effect=NotImplementedError), \
                mock.patch.object(grab.playlist, "mp4_url", mp4_url), \
                mock.patch.object(grab, "remote_size", lambda u, r: 100):
            self.assertEqual(g.fresh_same_file(job), links[1])


class StreamMode(unittest.TestCase):
    """One open-ended request, written as it comes; a dead stream is picked up from where it stopped."""

    def setUp(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "in"))
        self.g = grab.Grabber(os.path.join(d, "grabs"), os.path.join(d, "in"))
        self.data = os.urandom(5 * grab.CHUNK + 12345)
        self.calls, self.urls = [], []
        self._orig = grab._request

        test = self

        class Resp:
            def __init__(self, start, cut, final):
                self.status, self.pos, self.cut, self.final = 206, start, cut, final
                self.headers = {"Content-Range": "bytes %d-%d/%d" % (start, len(test.data) - 1, len(test.data))}

            def read(self, n):
                if self.cut is not None and self.pos >= self.cut:
                    raise OSError("timed out")   # the CDN went silent mid-stream
                end = len(test.data) if self.cut is None else min(self.cut, len(test.data))
                b = test.data[self.pos:min(end, self.pos + n)]
                self.pos += len(b)
                return b

            def geturl(self):
                return self.final

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        def fake(url, referer, start, end, timeout=30):
            self.calls.append((start, end))
            self.urls.append(url)
            # the redirector sends every request on to its node
            return Resp(start, 2 * grab.CHUNK + 777 if len(self.calls) == 1 else None, "https://node1.cdn.example/a.mp4")

        grab._request = fake

    def tearDown(self):
        grab._request = self._orig

    def test_whole_file_in_two_requests_after_a_stall(self):
        old, grab.MODE = grab.MODE, "stream"
        try:
            job = grab.Job(self.g, {"key": "s", "url": "https://cdn.example/a.mp4", "name": "a.mp4", "meta": {}})
            self.g.jobs["s"] = job
            job.start()
            job.workers[0].join(10)
        finally:
            grab.MODE = old
        self.assertEqual(job.status, "done", job.error)
        with open(job.dest, "rb") as f:
            self.assertEqual(f.read(), self.data)
        # open-ended both times; the second from the very byte the stall cut at (a CDN that stalls every
        # few MB must still get through: starting the chunk over each time never did, seen live)
        self.assertEqual(self.calls, [(0, None), (2 * grab.CHUNK + 777, None)])
        # the second goes straight to the node the redirector chose (the redirector itself hangs at times)
        self.assertEqual(self.urls, ["https://cdn.example/a.mp4", "https://node1.cdn.example/a.mp4"])


if __name__ == "__main__":
    unittest.main()
