"""python3 test_hplayer.py"""
import http.client
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

import grab
import playlist
import series
import endcredits
import server
import tv

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tv-app", "webos"))
import build_ipk


class ClientOk(unittest.TestCase):
    def test_loopback_manages(self):
        for method, path in (("GET", "/admin"), ("POST", "/api/delete"), ("POST", "/api/grab")):
            self.assertTrue(server.client_ok("127.0.0.1", method, path))

    def test_lan_only_watches(self):
        lan = "192.168.0.50"
        for method, path in (("GET", "/"), ("GET", "/api/library"), ("GET", "/media/Show/a.mp4"),
                             ("GET", "/file/a.jpg"), ("GET", "/subs/a.srt"), ("GET", "/api/remote/poll"),
                             ("POST", "/api/progress"), ("POST", "/api/remote/status"),
                             ("GET", "/api/recs"), ("POST", "/api/recs/hide"), ("POST", "/api/recs/signal"),
                             ("POST", "/api/like/questions"), ("POST", "/api/like/titles"),
                             ("POST", "/api/recs/later"), ("GET", "/api/like/lookup"),
                             ("GET", "/favicon.png"),
                             ("GET", "/api/search"), ("GET", "/api/find"), ("POST", "/api/find/voices"), ("GET", "/api/voices"), ("POST", "/api/voice"),
                             ("POST", "/api/find/add")):
            self.assertTrue(server.client_ok(lan, method, path), path)
        for method, path in (("GET", "/admin"), ("GET", "/api/downloads"), ("GET", "/api/info"),
                             ("GET", "/api/remote/status"), ("GET", "/static/admin.html"),
                             ("POST", "/api/grab"), ("POST", "/api/delete"), ("POST", "/api/upload"),
                             ("POST", "/api/import"), ("POST", "/api/series/add"), ("POST", "/api/tv/open"),
                             ("POST", "/api/library"), ("POST", "/media/a.mp4"),
                             ("POST", "/api/recs/refresh"), ("POST", "/api/recs/history")):
            self.assertFalse(server.client_ok(lan, method, path), path)

    def test_only_the_paired_tv_deletes(self):
        TV, PHONE = "192.168.0.20", "192.168.0.50"
        conf = {"kind": "samsung", "ip": TV, "key": "k", "cert_sha256": "tv-cert"}
        ask = lambda addr, path="/api/library/delete", method="POST": server.client_ok(addr, method, path)
        with mock.patch.object(tv, "load_conf", return_value=conf), \
             mock.patch.object(tv, "cert_at", return_value="tv-cert") as cert:
            self.assertTrue(ask("127.0.0.1"))
            self.assertFalse(ask(PHONE))
            cert.assert_not_called()                                 # another address: no is no, nobody is asked
            self.assertTrue(ask(TV))
            cert.assert_called_once_with(TV, tv.Samsung.port)
            self.assertFalse(ask(TV, method="GET"))
            for method, path in (("POST", "/api/delete"), ("POST", "/api/series/remove"), ("GET", "/api/trash"),
                                 ("POST", "/api/trash/restore"), ("POST", "/api/grab/cancel")):
                self.assertFalse(ask(TV, path, method), path)        # the TV gets the narrow call only
            cert.return_value = "phone-cert"                         # the router gave the TV's address to another device
            self.assertFalse(ask(TV))
            cert.side_effect = OSError("refused")                    # ... which has no such port at all
            self.assertFalse(ask(TV))
        with mock.patch.object(tv, "cert_at", return_value=None):
            for bad in ({}, dict(conf, key=None), dict(conf, cert_sha256=None), dict(conf, kind="other")):
                with mock.patch.object(tv, "load_conf", return_value=bad):
                    self.assertFalse(ask(TV), bad)                   # not paired: nobody


class Awake(unittest.TestCase):
    """The Mac is kept awake while hplayer is in use, and only then."""

    def setUp(self):
        self.now, self.busy, self.procs = 1000.0, False, []
        for p in (mock.patch.object(server.time, "monotonic", side_effect=lambda: self.now),
                  mock.patch.object(server.subprocess, "Popen", side_effect=self.popen)):
            p.start()
            self.addCleanup(p.stop)

    def popen(self, args):
        self.assertEqual(args, ["caffeinate", "-i", "-w", str(os.getpid())])
        p = mock.Mock()
        p.poll.return_value = None
        p.terminate.side_effect = lambda: setattr(p.poll, "return_value", 0)
        self.procs.append(p)
        return p

    def held(self, a, after=0):
        self.now += after
        a.step()
        return bool(self.procs) and self.procs[-1].poll() is None

    def test_sleeps_when_idle_and_wakes_up_for_the_tv(self):
        a = server.Awake(lambda: self.busy, always=False)
        self.assertTrue(self.held(a))                                 # just started: time to walk to the TV
        self.assertTrue(self.held(a, server.AWAKE_GRACE - 1))
        self.assertFalse(self.held(a, 2))
        a.touch()                                                     # the TV page reports
        self.assertTrue(self.held(a))
        self.assertTrue(self.held(a, 60))
        self.assertEqual(len(self.procs), 2)                          # one caffeinate at a time
        self.assertFalse(self.held(a, server.AWAKE_GRACE))

    def test_a_download_keeps_it_awake(self):
        a = server.Awake(lambda: self.busy, always=False)
        self.busy = True
        self.assertTrue(self.held(a, server.AWAKE_GRACE * 5))
        self.busy = False                                             # done: the grace starts now
        self.assertTrue(self.held(a, server.AWAKE_GRACE - 1))
        self.assertFalse(self.held(a, 2))

    def test_a_lost_caffeinate_is_started_again(self):
        a = server.Awake(lambda: self.busy, always=False)
        self.held(a)
        self.procs[0].poll.return_value = 1
        self.assertTrue(self.held(a))
        self.assertEqual(len(self.procs), 2)

    def test_always(self):
        a = server.Awake(lambda: self.busy, always=True)
        self.assertTrue(self.held(a, server.AWAKE_GRACE * 100))


class Views(unittest.TestCase):
    def test_watching_again_is_counted(self):
        old = server.PROGRESS_FILE
        server.PROGRESS_FILE = os.path.join(tempfile.mkdtemp(), "progress.json")
        try:
            server.save_progress("f", 5990, 6000)        # to the credits
            server.save_progress("f", 30, 6000)          # started again from the beginning
            self.assertNotIn("views", server.load_progress()["f"])   # opened and left at once: not yet
            server.save_progress("f", 1600, 6000)        # past a quarter: watched again
            server.save_progress("f", 1700, 6000)
            self.assertEqual(server.load_progress()["f"]["views"], 1)
            server.save_progress("g", 3000, 6000)
            server.save_progress("g", 30, 6000)          # rewound a film not finished: not a view
            self.assertNotIn("views", server.load_progress()["g"])
        finally:
            server.PROGRESS_FILE = old


class EndCredits(unittest.TestCase):
    """Frames as endcredits.swift reports them: a scene has no text, credits are text on black."""

    @staticmethod
    def frames(*parts):
        out = []
        for seconds, dark, text in parts:
            out += [{"t": 3.0 * (len(out) + i), "dark": dark, "text": text} for i in range(seconds // 3)]
        return out

    NAMES = [[0.5, 0.5], [0.5, 0.6]]

    @staticmethod
    def start(frames, before=6000):
        """find_start() for a tail that comes after `before` seconds of video; counted from the tail's start."""
        at = endcredits.find_start([dict(f, t=f["t"] + before) for f in frames], before + len(frames) * 3)
        return None if at is None else at - before

    def test_start_of_the_text_on_black(self):
        f = self.frames((300, 0.3, []), (60, 0.95, self.NAMES), (12, 1.0, []), (30, 0.9, self.NAMES), (6, 0.1, []))
        self.assertEqual(self.start(f), 300)

    def test_longest_run_wins(self):   # a dark scene with letters before, a scene and more names after
        f = self.frames((60, 0.3, []), (39, 0.85, [[0.7, 0.8]]), (240, 0.3, []), (150, 0.95, self.NAMES),
                        (60, 0.2, []), (30, 0.95, self.NAMES))
        self.assertEqual(self.start(f), 339)

    def test_never_more_than_a_tenth_of_the_video(self):
        f = self.frames((300, 0.3, []), (150, 0.95, self.NAMES))
        self.assertEqual(endcredits.find_start(f, 1600), None)      # placed at 300 of 1600: not even near the end
        shift = lambda d: [dict(x, t=x["t"] + d - 450) for x in f]   # the same tail at the end of a video of d seconds
        self.assertEqual(endcredits.find_start(shift(1600), 1600), 1450)
        self.assertIsNone(endcredits.find_start(shift(1400), 1400))

    def test_not_credits(self):
        logo = [[0.95, 0.95]]
        for f in (self.frames((300, 0.3, []), (6, 0.99, self.NAMES)),                      # a caption
                  self.frames((300, 0.3, logo), (60, 0.9, logo)),                          # a channel's logo in a dark scene
                  self.frames((300, 0.3, []), (39, 0.85, [[0.7, 0.8]]), (240, 0.3, []))):  # a dark scene with letters, seen
            self.assertIsNone(self.start(f))                        # live; real credits not found

    def test_watched_from_the_credits_found(self):
        d = tempfile.mkdtemp()
        marks = endcredits.Marks(d)
        with mock.patch.object(server, "PROGRESS_FILE", os.path.join(d, "progress.json")), \
                mock.patch.object(server, "CREDITS", marks):
            watched = lambda i: server.series.is_watched(server.load_progress()[i])
            server.save_progress("film", 6600, 7000)
            server.save_progress("old", 1285, 1345)             # watched by the old rule, the credits are later
            self.assertFalse(watched("film"))
            server.credits_found("film", 7000.5, 6530)
            server.credits_found("old", 1345, 1307)
            self.assertTrue(watched("film"))
            self.assertTrue(watched("old"))
            marks.marks = {"show": {"size": 1, "duration": 1345, "at": 1307}}
            server.save_progress("show", 1285, 1345)
            self.assertFalse(watched("show"))                   # the last scene still runs
            server.save_progress("show", 1308, 1345)
            self.assertTrue(watched("show"))
            server.save_progress("show", 1285, 1400)            # another file: the old rule
            self.assertNotIn("credits", server.load_progress()["show"])

    def test_each_file_is_looked_at_once(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "a.mp4")
        with open(path, "wb") as f:
            f.write(b"x")
        got = []
        with mock.patch.object(endcredits, "helper", return_value="tool"), mock.patch("builtins.print"), \
                mock.patch.object(endcredits, "detect", return_value=(100.0, 80.0)) as detect:
            endcredits.Marks(d).scan([("a.mp4", path)], lambda *a: got.append(a))
            endcredits.Marks(d).scan([("a.mp4", path)], lambda *a: got.append(a))   # read back from the file
            self.assertEqual((detect.call_count, got), (1, [("a.mp4", 100.0, 80.0)]))
            with open(path, "ab") as f:
                f.write(b"y")
            endcredits.Marks(d).scan([("a.mp4", path)])
            self.assertEqual(detect.call_count, 2)


class Discovery(unittest.TestCase):
    """SSDP replies as the TVs send them (lowercased, as discover() passes them on)."""
    SAMSUNG = ("http/1.1 200 ok\r\nlocation: http://192.168.1.20:7678/nservice/\r\n"
               "server: samsung-linux/4.1, upnp/1.0, samsung_upnp_sdk/1.0\r\n"
               "st: urn:dial-multiscreen-org:service:dial:1\r\n\r\n")
    LG = ("http/1.1 200 ok\r\nserver: webos/4.1.0 upnp/1.0\r\n"
          "st: urn:lge-com:service:webos-second-screen:1\r\n\r\n")
    OTHER_DIAL = ("http/1.1 200 ok\r\nserver: linux/3.8.13, upnp/1.0, portable sdk for upnp devices/1.6.18\r\n"
                  "st: urn:dial-multiscreen-org:service:dial:1\r\n\r\n")

    def test_each_tv_is_claimed_by_its_connector_only(self):
        kinds = lambda reply: [k for k, cls in tv.KINDS.items() if cls.claims(reply)]
        self.assertEqual(kinds(self.SAMSUNG), ["samsung"])
        self.assertEqual(kinds(self.LG), ["lg"])
        self.assertEqual(kinds(self.OTHER_DIAL), [])   # a Chromecast answers DIAL too

    def test_connectors_implement_the_interface(self):
        for cls in tv.KINDS.values():
            for name in ("claims", "_register", "open_url", "browser_in_front", "info"):
                self.assertIsNot(getattr(cls, name), getattr(tv.TV, name), "%s.%s" % (cls.__name__, name))
            self.assertTrue(cls.kind and cls.name and cls.ssdp_st and cls.port)

    def test_tv_json_from_before_connectors_is_a_paired_lg(self):
        with tempfile.TemporaryDirectory() as d:
            conf, tv.CONF = tv.CONF, os.path.join(d, "tv.json")
            try:
                with open(tv.CONF, "w") as f:
                    json.dump({"ip": "192.168.1.30", "client_key": "k", "cert_sha256": "c", "macs": ["aa:bb:cc:dd:ee:ff"]}, f)
                t = tv.find()
                self.assertEqual((type(t), t.host, t.key, t.conf["macs"]), (tv.LG, "192.168.1.30", "k", ["aa:bb:cc:dd:ee:ff"]))
            finally:
                tv.CONF = conf


class GrabOneFile(unittest.TestCase):
    """The CDN can answer the same link with another encode; a chunk of it must not go into the file."""
    class Resp:
        def __init__(self, total, data):
            self.status = 206
            self.headers = {"Content-Range": "bytes 0-%d/%d" % (len(data) - 1, total)}
            self.data = data
        def read(self, n=-1):
            b, self.data = self.data[:n], self.data[n:]
            return b
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    def job(self, total):
        return grab.Job(mock.Mock(dir="/tmp", inputs="/tmp"), {"key": "k", "url": "u", "name": "a.mp4", "total": total})

    def test_other_size_is_rejected(self):
        job = self.job(100)
        with mock.patch.object(grab, "_request", return_value=self.Resp(200, b"0123456789")):
            with self.assertRaises(grab.WrongFile):
                job._fetch(0, 9, attempts=1)

    def test_same_size_and_first_chunk_of_a_new_download_are_accepted(self):
        job = self.job(10)
        with mock.patch.object(grab, "_request", return_value=self.Resp(10, b"0123456789")):
            self.assertEqual(job._fetch(0, 9, attempts=1), (b"0123456789", 10))
        fresh = self.job(None)
        with mock.patch.object(grab, "_request", return_value=self.Resp(10, b"0123456789")):
            self.assertEqual(fresh._fetch(0, 9, attempts=1), (b"0123456789", 10))


class Sources(unittest.TestCase):
    """Player-specific code is loaded from local modules (never in git): the registry around them."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        with open(os.path.join(self.dir, "fake.py"), "w") as f:
            f.write("def claims(url): return url.startswith('https://fake.example/')\n"
                    "def fetch(embed, page=None, cookie=None): return {'kind': 'film', 'voices': []}\n"
                    "def mp4_url(embed, data, quality, size_of, cookie=None): return ('https://cdn/1.mp4', quality)\n"
                    "HINTS = {'frame': ['^https://fake.example/']}\n"
                    "def search(q, year=None, media=None, cookie_for=None, browser=None):\n"
                    "    return [{'title': q, 'year': year, 'page': 'https://fake.example/p/1', 'kind': 'film', 'label': 'fake'},\n"
                    "            {'title': 'no page'}]\n")
        with open(os.path.join(self.dir, "nosearch.py"), "w") as f:
            f.write("def claims(url): return False\n"
                    "def fetch(embed, page=None, cookie=None): return {}\n"
                    "def search(q, year=None, media=None, cookie_for=None, browser=None): raise OSError('site down')\n")
        with open(os.path.join(self.dir, "broken.py"), "w") as f:
            f.write("raise RuntimeError('boom')\n")
        self._env = os.environ.get("HPLAYER_SOURCES")
        os.environ["HPLAYER_SOURCES"] = self.dir
        self._dirs = playlist._dirs
        playlist._dirs = lambda: [self.dir]          # only the fake one, whatever is installed locally
        playlist._sources = None

    def tearDown(self):
        playlist._dirs = self._dirs
        playlist._sources = None
        if self._env is None:
            os.environ.pop("HPLAYER_SOURCES", None)
        else:
            os.environ["HPLAYER_SOURCES"] = self._env

    def test_dispatch(self):
        self.assertTrue(playlist.is_embed("https://fake.example/p/1"))
        self.assertFalse(playlist.is_embed("https://other.example/p/1"))
        self.assertEqual(playlist.mp4_url("https://fake.example/p/1", {}, 720, None), ("https://cdn/1.mp4", 720))
        self.assertIsNone(playlist.video_prefix("https://fake.example/p/1"))     # optional function missing
        self.assertEqual(playlist.hints(), [{"frame": ["^https://fake.example/"]}])

    def test_search_skips_broken_sites_and_bad_results(self):
        found = playlist.search("Title", 2020, "movie")
        self.assertEqual([(m.__name__, r["title"]) for m, r in found], [("hplayer_source_fake", "Title")])
        self.assertEqual(playlist.player(found[0][0], "https://fake.example/p/1"), "https://fake.example/p/1")

    def test_a_page_two_sources_found_is_listed_once(self):
        one, two = (mock.Mock(search=mock.Mock(return_value=[{"title": t, "page": "https://fake.example/p/1"}])) for t in "ab")
        with mock.patch.object(playlist, "searchers", return_value=[one, two]):
            self.assertEqual([(m, r["title"]) for m, r in playlist.search("x")], [(one, "a")])

    def test_matches_of_all_sites_are_one_list_by_title(self):
        def hit(site, title, year=None, kind="film"):
            return (site, {"title": title, "year": year, "kind": kind})
        found = [hit("a", "Saga and the Long Winter Road", 2004), hit("a", "Saga: Dawn", 2002), hit("a", "Saga", 1980),
                 hit("a", "Other Saga", 2001),
                 hit("b", "Saga. Dawn (2002)"), hit("b", "Сага / Saga", 2001), hit("b", "Saga", 2001, "series")]
        got = [(s, r["title"], r["year"]) for s, r in playlist.rank(found, ("Сага", "Saga"), 2001, "movie")]
        self.assertEqual(got, [("b", "Сага / Saga", 2001), ("b", "Saga", 2001), ("a", "Saga", 1980),
                               ("a", "Saga: Dawn", 2002), ("b", "Saga. Dawn (2002)", None),
                               ("a", "Saga and the Long Winter Road", 2004), ("a", "Other Saga", 2001)])
        self.assertEqual(playlist.rank([], ("Saga", None)), [])

    def test_tv_names_results_by_id_never_by_url(self):
        items = server.find_on_sites("Title", year=2020)
        self.assertEqual(len(items), 1)
        self.assertNotIn("page", items[0])
        self.assertEqual(server._found(items[0]["id"])["page"], "https://fake.example/p/1")
        with self.assertRaises(ValueError):
            server._found("https://evil.example/")

    def test_browser_page_comes_back_from_the_extension(self):
        def fake_open(args):
            rid = args[-1].split("#hplayer-fetch=")[1]
            threading.Timer(0.05, server.browser_page_arrived, args=({"id": rid, "html": "<p>ok</p>", "frames": ["https://p/1"]},)).start()
        with mock.patch.object(server.subprocess, "Popen", side_effect=fake_open):
            page = server.browser_page("https://site.example/search?q=x", wait=2)
        self.assertEqual((page["html"], page["frames"]), ("<p>ok</p>", ["https://p/1"]))
        with mock.patch.object(server.subprocess, "Popen"), mock.patch.object(server.subprocess, "run") as run:
            with self.assertRaises(OSError):
                server.browser_page("https://site.example/", wait=0.1)
        self.assertIn("hplayer-fetch=", run.call_args[0][0][-1])   # the tab it opened is closed again
        self.assertFalse(server.browser_page_arrived({"id": "unknown"})["ok"])

    def test_browser_page_makes_the_requests_a_source_asks_for(self):
        def steps(page):
            r = yield {"url": "/save", "method": "POST", "body": page["html"]}
            if r["status"] != 200:
                raise ValueError("not saved")
            return {"saved": r["text"]}

        def extension(status, answer=True):
            def fake_open(args):
                rid = args[-1].split("#hplayer-fetch=")[1]

                def run():
                    got = server.browser_page_arrived({"id": rid, "html": "<p>film</p>"})
                    self.assertEqual(got["request"]["body"], "<p>film</p>")
                    if answer:
                        self.assertNotIn("request", server.browser_page_arrived({"id": rid, "response": {"status": status, "text": "yes"}}))
                threading.Timer(0.02, run).start()
            return mock.patch.object(server.subprocess, "Popen", side_effect=fake_open)
        with extension(200):
            self.assertEqual(server.browser_page("https://site.example/f", wait=2, steps=steps), {"saved": "yes"})
        with extension(500), self.assertRaises(ValueError):
            server.browser_page("https://site.example/f", wait=2, steps=steps)
        with extension(200, answer=False), mock.patch.object(server.subprocess, "run"), self.assertRaises(server.Unconfirmed):
            server.browser_page("https://site.example/f", wait=0.3, steps=steps)     # sent, never answered: maybe saved

    def test_ratings_go_only_to_accounts_that_are_on(self):
        mod = mock.Mock(rate=mock.Mock(return_value={"rating": 8}))
        film = {"tmdb": 98, "rating": 8, "watched": None, "review": None}
        with mock.patch.object(playlist, "_raters", {"site": mod}), mock.patch.object(playlist, "_sources", []):
            with mock.patch.dict(os.environ, {"HPLAYER_RATE_WITH": ""}):
                self.assertEqual(playlist.rate(film, None), {})
            with mock.patch.dict(os.environ, {"HPLAYER_RATE_WITH": "site"}):
                self.assertEqual(playlist.rate(film, None), {"site": {"rating": 8}})
        self.assertFalse(server.client_ok("192.168.0.50", "GET", "/api/recs/rate"))
        with mock.patch.object(server, "may_delete", return_value=False):
            self.assertFalse(server.client_ok("192.168.0.50", "POST", "/api/recs/rate"))       # may end up in a public profile
        with mock.patch.object(server, "may_delete", return_value=True):
            self.assertTrue(server.client_ok("192.168.0.50", "POST", "/api/recs/rate"))

    def test_ratings_wait_until_they_are_sent(self):
        films = [("movie:1", {"tmdb": 1}), ("movie:2", {"tmdb": 2})]
        sent = []

        class FakeRecs:
            def to_send(self): return films[:]
            def sent(self, key, film, error=None, unsure=False):
                sent.append((key, error, unsure))
                if not error:
                    films.pop(0)
        with mock.patch.object(server, "RECS", FakeRecs()), mock.patch.object(playlist, "raters", return_value={"site": 1}):
            with mock.patch.object(playlist, "rate", side_effect=[{}, server.Unconfirmed("no answer")]):
                server.send_ratings()
            self.assertEqual(sent, [("movie:1", None, False), ("movie:2", "no answer", True)])   # stops at the first failure
            with mock.patch.object(server.threading, "Thread") as t:
                server.send_ratings_soon(again=True)
                t.assert_not_called()                      # it just failed: not again on every hello
                server.send_ratings_soon()
                t.assert_called_once()                     # a new rating tries at once
            server.RATE_FAILED[0] = 0.0
            with mock.patch.object(playlist, "rate", side_effect=KeyError("a bug in the module")):
                server.send_ratings()
            self.assertGreater(server.RATE_FAILED[0], 0)   # counts as a failure too, else every hello would open a tab
        server.RATE_FAILED[0] = 0.0

    def test_the_diary_day_is_when_it_was_watched_to_the_credits(self):
        import time
        at = time.mktime((2026, 12, 25, 1, 8, 0, 0, 0, -1))
        items = [{"id": "a.mp4", "title": "A"}, {"id": "b.mp4", "title": "B"}]
        prog = {"a.mp4": {"position": 5990, "duration": 6000, "updated": at}, "b.mp4": {"position": 600, "duration": 6000, "updated": at}}
        is_title = lambda key, title: key == {"A": "movie:1", "B": "movie:2"}[title]
        with mock.patch.object(server, "library_items", return_value=items), mock.patch.object(server, "load_progress", return_value=prog), \
                mock.patch.object(server.RECS, "is_title", side_effect=is_title):
            self.assertEqual(server.watched_day("movie:1"), "2026-12-24")      # past midnight: the evening before
            self.assertIsNone(server.watched_day("movie:2"))                   # given up: no diary entry

    def test_unknown_player(self):
        with self.assertRaises(ValueError):
            playlist.fetch("https://other.example/p/1")


class SeriesVoice(unittest.TestCase):
    """An episode not out in the chosen voice yet is left out, not taken in another voice."""

    def sub(self, voice):
        ep = lambda n, voices: {"episode": n, "title": "E%d" % n, "voices": [{"title": v, "data": v + str(n)} for v in voices]}
        return {"name": "Show", "voice": voice, "seasons": [{"season": 1, "episodes": [
            ep(1, ["Voice A", "Voice B"]), ep(2, ["Voice A", "Voice B"]), ep(3, ["Voice B"])]}]}

    def eps(self, voice):
        return [(e, v["title"]) for _s, e, _t, v in series.Series._episodes(None, self.sub(voice))]

    def test_chosen_voice_only(self):
        self.assertEqual(self.eps("Voice A"), [(1, "Voice A"), (2, "Voice A")])      # episode 3 waits for Voice A

    def test_voice_gone_is_never_another_voice(self):
        # seen live: the chosen voice vanished from the playlist and the next episode came in another one
        self.assertEqual(self.eps("Renamed"), [(1, "Renamed"), (2, "Renamed"), (3, "Renamed")])
        self.assertTrue(all(v["data"] is None for _s, _e, _t, v in series.Series._episodes(None, self.sub("Renamed"))))

    def test_a_voice_missing_from_a_fresh_playlist_is_kept(self):
        old, new = self.sub("")["seasons"], self.sub("")["seasons"]
        for e in new[0]["episodes"]:
            e["voices"] = [v for v in e["voices"] if v["title"] != "Voice A"]
        got = series.keep_lost_voices(old, new)
        self.assertEqual([[v["title"] for v in e["voices"]] for e in got[0]["episodes"]],
                         [["Voice B", "Voice A"], ["Voice B", "Voice A"], ["Voice B"]])
        self.assertEqual(series.keep_lost_voices(old, []), old)        # even when only that voice had the season


class SwitchVoice(unittest.TestCase):
    """Another voice-over for a whole series: files in other voices go, the ones it does not have stay."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        d = self.d.name
        self.grabs = series.grab.Grabber(os.path.join(d, "grabs"), os.path.join(d, "in"))
        self.S = series.Series(os.path.join(d, "s.json"), os.path.join(d, "in"), self.grabs)
        self.sub = dict(SeriesVoice().sub("Voice B"), id="1", embed="x", quality=1080)
        self.S.subs = [self.sub]
        os.makedirs(os.path.join(d, "in", "Show"))
        for n, side in ((1, {"title": "mine"}), (2, {"voice": "Voice A"}), (3, {})):
            open(self.path(n), "wb").close()
            if side:
                series.grab.write_sidecar(self.path(n), side)

    def tearDown(self):
        self.d.cleanup()

    def path(self, n):
        return os.path.join(self.d.name, "in", "Show", "Show.S01E%02d.mp4" % n)

    def test_switch(self):
        with mock.patch.object(self.grabs, "_fresh_url", return_value=("u", 1080)):
            self.S.set_voice(self.sub, "Voice A")
        self.assertFalse(os.path.exists(self.path(1)))                  # was in Voice B (the series' voice then)
        self.assertTrue(os.path.exists(self.path(2)))                   # in Voice A already
        self.assertTrue(os.path.exists(self.path(3)))                   # not out in Voice A: stays, labelled
        self.assertEqual(series.grab.read_sidecar(self.path(3))["voice"], "Voice B")
        self.assertEqual(len(self.S._local_episodes()), 2)              # and retention still sees it

    def test_nothing_changes_when_the_voice_gives_no_video(self):
        with mock.patch.object(self.grabs, "_fresh_url", side_effect=ValueError("no link")):
            with self.assertRaises(ValueError):
                self.S.set_voice(self.sub, "Voice A")
        self.assertEqual(self.sub["voice"], "Voice B")
        self.assertTrue(os.path.exists(self.path(1)))

    def test_refused(self):
        with self.assertRaises(ValueError):
            self.S.set_voice(self.sub, "Nobody")
        with self.assertRaises(ValueError):                             # the episode on the screen is not out in it
            self.S.set_voice(self.sub, "Voice A", "Show/Show.S01E03.mp4")

    def test_unknown_voice_deletes_nothing(self):
        pl = {"kind": "series", "seasons": self.sub["seasons"]}
        with mock.patch.object(series.playlist, "fetch", return_value=pl):
            with self.assertRaises(ValueError):                         # added again with a made-up voice
                self.S.add("x", None, "Show", "Nobody", 1080)
            self.S.add("x", None, "Show", "", 1080)                     # no voice named: keeps the one it has
        self.assertEqual(self.sub["voice"], "Voice B")
        self.sub["voice"] = "Nobody"                                    # and even if one got in
        self.S._replace_files(self.sub, "Voice B")
        self.assertTrue(all(os.path.exists(self.path(n)) for n in (1, 2, 3)))

    def test_queued_episodes_change_voice(self):
        self.S.prefetch(["Show/Show.S01E03.mp4"])
        os.remove(self.path(1))
        self.S.prefetch(["Show/Show.S01E01.mp4"])
        with mock.patch.object(self.grabs, "_fresh_url", return_value=("u", 1080)):
            self.S.set_voice(self.sub, "Voice A")
        self.assertEqual([(q["episode"], q["voice"], q["data"]) for q in self.grabs.queue], [(1, "Voice A", "Voice A1")])


class NewEpisodes(unittest.TestCase):
    """What the site added after the last episode we had: announced, downloaded ahead, gone once started."""
    E = "Show/Show.S01E%02d.mp4"

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        d = self.d.name
        os.makedirs(os.path.join(d, "in"))
        self.grabs = series.grab.Grabber(os.path.join(d, "grabs"), os.path.join(d, "in"))
        self.S = series.Series(os.path.join(d, "s.json"), os.path.join(d, "in"), self.grabs)
        self.sub = {"id": "1", "name": "Show", "voice": "A", "embed": "x", "quality": 1080, "seasons": self.seasons(1, 2)}
        self.S.subs = [self.sub]
        self.seen = {self.E % 1: {"position": 100, "duration": 100, "updated": 1},
                     self.E % 2: {"position": 100, "duration": 100, "updated": 2}}

    def seasons(self, *ns, voice="A"):
        return [{"season": 1, "episodes": [{"episode": n, "title": "E%d" % n, "voices": [{"title": voice, "data": str(n)}]}
                                           for n in ns]}]

    def site_has(self, seasons):
        with mock.patch.object(playlist, "fetch", return_value={"kind": "series", "seasons": seasons}):
            self.S._refetch(self.sub)

    def queued(self):
        return [q["episode"] for q in self.grabs.queue]

    def test_found_announced_and_gone_once_started(self):
        self.site_has(self.seasons(1, 2, 3))
        self.assertEqual(list(self.S.new_ids(self.seen)), [self.E % 3])
        self.assertEqual(self.S.new_ids({}), {})                 # a series nobody has started is not news
        self.site_has(self.seasons(1, 2, 3))                     # read again: still the same news
        self.assertEqual(list(self.S.new_ids(self.seen)), [self.E % 3])
        self.S.drop_new(self.E % 3)
        self.assertEqual(self.S.new_ids(self.seen), {})

    def test_survives_a_restart_and_expires(self):
        self.site_has(self.seasons(1, 2, 3))
        again = series.Series(self.S.path, self.S.inputs, self.grabs)
        again.load()
        self.assertEqual(list(again.new_ids(self.seen)), [self.E % 3])
        self.sub["new"][self.E % 3] -= (series.NEW_DAYS + 1) * 86400
        self.assertEqual(self.S.new_ids(self.seen), {})

    def test_only_what_comes_after_the_last_one(self):
        self.sub["seasons"] = self.seasons(1, 3)
        self.site_has(self.seasons(1, 2, 3))                     # the voice-over filled a gap: not a new episode
        self.assertEqual(self.S.new_ids(self.seen), {})

    def test_another_voice_is_not_news(self):
        self.site_has(self.seasons(1, 2) + [{"season": 2, "episodes": self.seasons(1, voice="B")[0]["episodes"]}])
        self.assertEqual(self.S.new_ids(self.seen), {})

    def test_downloaded_ahead_when_caught_up(self):
        self.site_has(self.seasons(1, 2, 3, 4))
        self.S.prefetch_new({self.E % 1: self.seen[self.E % 1]})     # episode 2 is not watched yet
        self.assertEqual(self.queued(), [])
        self.S.prefetch_new(self.seen)
        self.assertEqual(self.queued(), [3])                     # one ahead, not both
        self.grabs.clear_queue()
        self.S.prefetch_new(self.seen)
        self.assertEqual(self.queued(), [])                      # cancelled by hand: does not come back

    def test_out_while_the_last_one_plays(self):
        self.S.prefetch_next(self.E % 2)                         # playing the last one there is
        self.site_has(self.seasons(1, 2, 3))
        self.S.prefetch_next(self.E % 2)
        self.assertEqual(self.queued(), [3])

    def test_watched_and_deleted_is_not_downloaded_again(self):
        self.site_has(self.seasons(1, 2, 3))
        self.S.prefetch_new(dict(self.seen, **{self.E % 3: {"position": 100, "duration": 100, "updated": 3}}))
        self.assertEqual(self.queued(), [])

    def test_next_date(self):
        today = series.datetime.date(2027, 1, 5)
        at = lambda e, d: (lambda title, last: {"season": 1, "episode": e, "date": d, "ended": False})
        shows = lambda: self.S.shows(today)["Show"]
        self.S.update_next(at(3, "2027-01-10"))
        self.assertEqual(shows()["next"], {"season": 1, "episode": 3, "date": "2027-01-10", "aired": False})
        self.S.update_next(at(9, "2030-01-01"))                  # asked less than a day ago: kept
        self.assertEqual(shows()["next"]["episode"], 3)
        self.sub["next"]["date"] = "2027-01-03"
        self.assertTrue(shows()["next"]["aired"])                # out, but not on the site yet
        self.sub["next"]["date"] = "2026-01-03"                  # out long ago: the site numbers them its own way
        self.assertIsNone(shows()["next"])
        self.sub["next"]["date"] = "2027-01-10"
        self.site_has(self.seasons(1, 2, 3))                     # it is here: the old date is about it no more
        self.assertIsNone(shows()["next"])

    def test_next_date_failing_for_one_series_keeps_the_rest(self):
        self.S.subs = [dict(self.sub, name="Bad"), self.sub]
        def lookup(title, last):
            if title == "Bad":
                raise OSError("down")
            return {"season": 1, "episode": 3, "date": "2027-01-10", "ended": False}
        self.S.update_next(lookup)
        self.assertEqual(self.sub["next"]["episode"], 3)

    def test_unreadable_playlist_is_told(self):
        with mock.patch.object(playlist, "fetch", side_effect=OSError("HTTP Error 404")):
            self.S._refetch(self.sub)
        self.assertIn("404", self.S.shows()["Show"]["note"])


class FilmVersions(unittest.TestCase):
    def test_same_film_is_one(self):
        f = lambda iid, title, year=2010, show=None: {"id": iid, "title": title, "year": year, "series": show}
        got = server.mark_versions([f("a.mp4", "Film"), f("a [2].mp4", "Film", "2010"), f("b.mp4", "Film", 1980),
                                    f("s.mp4", "Film", 2010, "Show")])
        self.assertEqual([i.get("film") for i in got], ["a.mp4", "a.mp4", None, None])

    def test_download_writes_where_it_came_from(self):
        with tempfile.TemporaryDirectory() as d:
            g = server.grab.Grabber(os.path.join(d, "grabs"), os.path.join(d, "in"))
            job = server.grab.Job(g, {"key": "k", "url": "u", "name": "Film.mp4", "page": "https://site.example/1",
                                      "meta": {"title": "Film", "voice": "Dub", "embed": "e"}})
            g.link(job)
            self.assertEqual(server.grab.read_sidecar(job.dest),
                             {"title": "Film", "voice": "Dub", "embed": "e", "page": "https://site.example/1"})


class OriginalTrack(unittest.TestCase):
    # the site's "English (Original)" file: the Russian dub first and enabled, the original second (seen live)
    TRACKS = [{"lang": "rus", "default": True}, {"lang": "eng", "default": False}]

    def test_original_voice_plays_the_original_track(self):
        self.assertEqual(server.original_track(self.TRACKS, "English (Original)"), 1)
        self.assertEqual(server.original_track(self.TRACKS, "Оригинал"), 1)

    def test_the_server_serves_it_without_being_asked(self):
        # the TV started the episode before it was downloaded: it knows no tracks and asks without ?a=
        tracks = [{"type": "vide"}, {"type": "soun", "lang": "rus", "enabled": True}, {"type": "soun", "lang": "eng"}]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(server, "mp4_tracks", return_value=tracks):
            path = os.path.join(d, "Show.S15E01.mp4")
            open(path, "wb").close()
            with open(os.path.join(d, "Show.S15E01.json"), "w") as f:
                json.dump({"series": "Show", "voice": "English (Original)"}, f)
            self.assertEqual(server.default_audio(path), 1)
            with open(os.path.join(d, "Show.S15E01.json"), "w") as f:
                json.dump({"series": "Show", "voice": "English (Original)", "audio": 0}, f)
            self.assertEqual(server.default_audio(path), 0)          # chosen in the admin page: it wins

    def test_a_dub_keeps_the_file_default(self):
        self.assertIsNone(server.original_track(self.TRACKS, "HDrezka Studio (Проф. многоголосый)"))
        self.assertIsNone(server.original_track(self.TRACKS, None))
        self.assertIsNone(server.original_track([{"lang": "rus"}, {"lang": "und"}], "English (Original)"))   # nothing else to pick
        self.assertIsNone(server.original_track(None, "English (Original)"))                                 # one track only


class WebOSApp(unittest.TestCase):
    """The LG app: an IPK that opkg on the TV reads, and the server choosing it over the browser."""

    def members(self, ipk):
        self.assertTrue(ipk.startswith(b"!<arch>\n"))
        out, i = {}, 8
        while i < len(ipk):
            head = ipk[i:i + 60]
            self.assertEqual(head[58:60], b"`\n")
            name, size = head[:16].decode().strip(), int(head[48:58])
            out[name] = ipk[i + 60:i + 60 + size]
            i += 60 + size + size % 2
        return out

    def test_ipk_layout(self):
        ipk = self.members(build_ipk.build("http://192.168.1.10:8080/"))
        self.assertEqual(list(ipk), ["debian-binary", "control.tar.gz", "data.tar.gz"])
        self.assertEqual(ipk["debian-binary"], b"2.0\n")
        with tarfile.open(fileobj=io.BytesIO(ipk["control.tar.gz"])) as t:
            control = t.extractfile("./control").read().decode()
        fields = dict(line.split(": ", 1) for line in control.strip().split("\n"))
        self.assertEqual((fields["Package"], fields["Architecture"]), (tv.LG_APP, "all"))
        for f in ("Version", "Section", "Priority", "Installed-Size", "Maintainer", "Description"):
            self.assertTrue(fields.get(f), f)
        with tarfile.open(fileobj=io.BytesIO(ipk["data.tar.gz"])) as t:
            app = "./usr/palm/applications/%s/" % tv.LG_APP
            info = json.load(t.extractfile(app + "appinfo.json"))
            page = t.extractfile(app + "index.html").read().decode()
            for n in ("icon.png", "largeIcon.png"):
                self.assertTrue(t.extractfile(app + n).read().startswith(b"\x89PNG"))
            pkg = json.load(t.extractfile("./usr/palm/packages/%s/packageinfo.json" % tv.LG_APP))
            self.assertTrue(all(m.uid == 0 and m.gid == 0 for m in t.getmembers()))
        self.assertEqual((info["id"], info["type"], info["main"]), (tv.LG_APP, "web", "index.html"))
        self.assertTrue(info["disableBackHistoryAPI"])   # Back goes to the page, which does history.back itself
        self.assertEqual((pkg["id"], pkg["app"]), (tv.LG_APP, tv.LG_APP))
        self.assertIn('content="http://192.168.1.10:8080/"', page)
        self.assertNotIn("HPLAYER_URL", page)

    def lg(self, apps, foreground="x"):
        t = tv.LG("192.168.1.30")
        calls = []
        def request(uri, payload=None):
            calls.append((uri, payload))
            if uri.endswith("listLaunchPoints"):
                return {"launchPoints": [{"id": a} for a in apps]}
            if uri.endswith("getForegroundAppInfo"):
                return {"appId": foreground}
            return {}
        t.request = request
        return t, calls

    def test_open_url_prefers_the_app(self):
        t, calls = self.lg([tv.LG_BROWSER, tv.LG_APP])
        self.assertTrue(t.open_url("http://m:8080/#play/x"))
        self.assertTrue(t.in_app)
        self.assertEqual(calls[-1], ("ssap://system.launcher/launch", {"id": tv.LG_APP, "params": {"url": "http://m:8080/#play/x"}}))

    def test_open_url_falls_back_to_the_browser(self):
        t, calls = self.lg([tv.LG_BROWSER])
        self.assertTrue(t.open_url("http://m:8080/"))
        self.assertFalse(t.in_app)
        self.assertEqual(calls[-1], ("ssap://system.launcher/open", {"target": "http://m:8080/"}))

    def test_app_in_front_counts_as_ours(self):
        for app, ours in ((tv.LG_APP, True), (tv.LG_BROWSER, True), ("com.webos.app.home", False)):
            t, _ = self.lg([], foreground=app)
            self.assertEqual(t.browser_in_front(), ours, app)

    def test_screensaver_that_refuses_to_light_is_saver(self):
        t, calls = self.lg([])
        def request(uri, payload=None):
            if uri.endswith("getPowerState"):
                return {"state": "Screen Saver"}
            raise RuntimeError("401 insufficient permissions")
        t.request = request
        self.assertEqual(t._screen(), "saver")

    def test_no_fullscreen_click_in_the_app(self):
        for in_app in (True, False):
            fake = mock.Mock(in_app=in_app, host="192.168.1.30", ws=object())
            fake.power_on.return_value = "on"
            fake.open_url.return_value = True
            with mock.patch.object(tv, "find", return_value=fake), \
                 mock.patch.object(server, "tv_fullscreen") as fs, \
                 mock.patch.object(server.threading, "Thread", side_effect=lambda target, **kw: mock.Mock(start=target)):
                r = server.tv_open_fullscreen("/")
            self.assertEqual(r["app"], in_app)
            self.assertEqual(fs.called, not in_app)


class TvMoved(unittest.TestCase):
    """The router gave the paired TV another address."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = mock.patch.object(tv, "CONF", os.path.join(d.name, "tv.json"))
        p.start()
        self.addCleanup(p.stop)
        tv.save_conf({"kind": "lg", "ip": "192.168.1.30", "key": "k", "cert_sha256": "ours", "macs": ["aa:bb:cc:dd:ee:ff"]})

    def relocate(self, certs):
        def ws(ip, port, path="/", timeout=10):
            if ip not in certs:
                raise OSError("no route to host")
            return mock.Mock(fingerprint=certs[ip])
        hits = [("samsung", "192.168.1.20")] + [("lg", ip) for ip in certs]
        with mock.patch.object(tv, "discover", return_value=hits), mock.patch.object(tv, "WS", side_effect=ws), \
                mock.patch("builtins.print"):
            t = tv.find()
            return t.relocate(), t.host, tv.load_conf()

    def test_found_by_its_certificate_and_saved(self):
        ok, host, conf = self.relocate({"192.168.1.40": "another", "192.168.1.51": "ours"})
        self.assertEqual((ok, host, conf["ip"], conf["key"]), (True, "192.168.1.51", "192.168.1.51", "k"))

    def test_another_tv_is_not_ours(self):
        ok, host, conf = self.relocate({"192.168.1.40": "another"})
        self.assertEqual((ok, host, conf["ip"]), (False, "192.168.1.30", "192.168.1.30"))

    def test_connect_follows_the_tv(self):
        sock = mock.Mock(fingerprint="ours")
        with mock.patch.object(tv, "discover", return_value=[("lg", "192.168.1.51")]), mock.patch("builtins.print"), \
                mock.patch.object(tv, "WS", side_effect=[OSError("host is down"), sock, sock]), \
                mock.patch.object(tv.LG, "_register", return_value="k"):
            self.assertEqual(tv.find().connect().host, "192.168.1.51")


class SamsungWake(unittest.TestCase):
    """A Samsung in standby answers on the network and says PowerState "standby": that is not "on"."""

    def make(self, states):
        t = tv.Samsung("192.168.1.20")
        t.conf = {"macs": ["AA:BB:CC:DD:EE:FF"]}
        t.sent, t.states = [], list(states)
        t.reachable = lambda timeout=1.0: True
        t.info = lambda: {"PowerState": t.states.pop(0) if len(t.states) > 1 else t.states[0]}

        def connect(pair_wait=60):
            t.ws = mock.Mock(send=t.sent.append)
            return t
        t.connect = connect
        return t

    def test_standby_is_woken_with_one_power_key(self):
        t = self.make(["standby", "standby", "standby", "on"])
        with mock.patch.object(tv, "wol") as wol, mock.patch.object(tv.time, "sleep"):
            self.assertEqual(t.power_on(wait=60), "woke")
        keys = [m["params"]["DataOfCmd"] for m in t.sent if m.get("method") == "ms.remote.control"]
        self.assertEqual(keys, ["KEY_POWER"])   # a second press would turn it off again
        self.assertTrue(wol.called)

    def test_on_is_left_alone(self):
        t = self.make(["on"])
        with mock.patch.object(tv, "wol") as wol:
            self.assertEqual(t.power_on(), "on")
        self.assertFalse(wol.called)
        self.assertEqual(t.sent, [])

    def test_close_forgets_the_socket(self):
        t = self.make(["on"])
        t.connect()
        t.close()
        self.assertIsNone(t.ws)


class AddFromSearch(unittest.TestCase):
    """After "Add" the TV is answered at once and follows the download; the film is listed before it plays."""

    def job(self, **kw):
        j = mock.Mock(name="job", linked=False, source=None, status="downloading", created=1.0, total=100, speed=0,
                      note=None, error=None, meta={"title": "Film", "year": 2015})
        j.name = "Film (2015).mp4"
        j.have.return_value = 10
        j.info.return_value = {"key": "k", "have": 10, "total": 100}
        for k, v in kw.items():
            setattr(j, k, v)
        return j

    def test_preparing_film_is_listed_not_playable(self):
        with mock.patch.dict(server.GRABS.jobs, {"k": self.job()}, clear=True):
            items = server.preparing_items(set())
        self.assertEqual([(i["id"], i["download"]["preparing"], i["download"]["streamable"]) for i in items],
                         [("Film (2015).mp4", True, False)])
        with mock.patch.dict(server.GRABS.jobs, {"k": self.job(linked=True)}, clear=True):
            self.assertEqual(server.preparing_items(set()), [])   # playable: the file itself is listed

    def test_status_follows_the_download(self):
        server.ADDS["a"] = {"state": "downloading", "id": "Film (2015).mp4", "key": "k", "at": 0}
        j = self.job()
        with mock.patch.dict(server.GRABS.jobs, {"k": j}, clear=True):
            self.assertEqual(server.find_status("a")["state"], "downloading")
            j.linked = True
            self.assertEqual(server.find_status("a")["state"], "ready")
            j.linked, j.status, j.error = False, "error", "the CDN does not give the file"
            self.assertEqual(server.find_status("a")["error"], "the CDN does not give the file")
        with self.assertRaises(ValueError):
            server.find_status("nope")

    def test_stale_result_fails_before_any_thread(self):
        with mock.patch.object(server.threading, "Thread") as th:
            with self.assertRaises(ValueError):
                server.find_add_async("gone", "Voice", {})
        th.assert_not_called()


class Deleting(unittest.TestCase):
    """From the TV: what downloads again by itself is erased, anything else waits in the bin. In a temporary folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.inputs = os.path.join(d, "in")
        self.grabs = grab.Grabber(os.path.join(d, "grabs"), self.inputs)
        self.series = series.Series(os.path.join(d, "s.json"), self.inputs, self.grabs)
        self.recs = mock.Mock()
        self.free = 500 * 1024 ** 3
        usage = lambda _p: mock.Mock(free=self.free, total=10 ** 12)
        for p in (mock.patch.multiple(server, INPUTS=self.inputs, GRABS=self.grabs, SERIES=self.series, RECS=self.recs,
                                      PROGRESS_FILE=os.path.join(d, "progress.json")),
                  mock.patch.object(server.shutil, "disk_usage", side_effect=usage)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.series.subs = [dict(SeriesVoice().sub("Voice A"), id="1", embed="x", quality=1080)]   # Show: E01, E02
        for f in ("Film.mp4", "Film.jpg", "Film.srt", "Film [2].mp4", "Other.mp4", "Show/Show.S01E01.mp4", "Show/folder.jpg",
                  "Show/S09E09.mp4", "Show 2/a.S01E01.mp4", "Show 2/a.S01E02.mp4", "Show 2/folder.jpg"):
            self.put(f)
        for f, meta in (("Film", {"title": "Film", "year": 2010}), ("Film [2]", {"title": "Film", "year": 2010}),
                        ("Show/Show.S01E01", {"series": "Show", "season": 1, "episode": 1})):
            grab.write_sidecar(os.path.join(self.inputs, f + ".mp4"), meta)

    def put(self, rel):
        path = os.path.join(self.inputs, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(rel.encode())

    def files(self):
        return {os.path.relpath(os.path.join(d, f), self.inputs) for d, _s, fs in os.walk(self.inputs) for f in fs
                if ".trash" not in d}

    def library(self):
        return {i["id"]: bool((i["download"] or {}).get("remote")) for i in server.library_items()}

    def test_a_film_goes_with_its_voice_overs_and_can_be_restored(self):
        before = self.files()
        server.save_progress("Film.mp4", 5990, 6000)
        self.assertTrue(server.delete_from_library("Film [2].mp4")["restorable"])
        self.assertEqual(before - self.files(), {"Film.mp4", "Film.jpg", "Film.json", "Film.srt", "Film [2].mp4", "Film [2].json"})
        self.assertNotIn("Film.mp4", self.library())
        self.assertEqual(self.recs.remember.call_args[0][0][0]["title"], "Film")   # still known as watched
        entry, = server.bin_list()
        self.assertEqual((entry["title"], entry["files"]), ("Film", 6))
        self.put("Film.mp4")                                     # the same film was put there again
        with self.assertRaises(FileExistsError):
            server.restore_from_bin(entry["id"])
        os.remove(os.path.join(self.inputs, "Film.mp4"))
        server.restore_from_bin(entry["id"])
        self.assertEqual(self.files(), before)
        with open(os.path.join(self.inputs, "Film.mp4"), "rb") as f:
            self.assertEqual(f.read(), b"Film.mp4")
        self.assertEqual(server.load_progress()["Film.mp4"]["position"], 5990)
        self.assertEqual(server.bin_list(), [])
        with self.assertRaises(FileNotFoundError):
            server.restore_from_bin(entry["id"])

    def test_the_bin_is_emptied_after_three_days_or_when_the_disk_is_full(self):
        server.save_progress("Film.mp4", 5990, 6000)
        server.delete_from_library("Film.mp4")
        server.purge_bin()
        self.assertEqual(len(server.bin_list()), 1)
        with mock.patch.object(server.time, "time", return_value=server.time.time() + 3.1 * 86400):
            server.purge_bin()
        self.assertEqual(server.bin_list(), [])
        self.assertEqual(server.load_progress(), {})             # forgotten only now
        self.free = 10 * 1024 ** 3
        self.assertFalse(server.delete_from_library("Other.mp4")["restorable"])
        self.assertEqual(server.bin_list(), [])

    def test_a_new_episode_deleted_unwatched_is_not_downloaded_ahead_again(self):
        self.put("Show/Show.S01E02.mp4")                         # downloaded ahead: episode 1 is watched
        server.save_progress("Show/Show.S01E01.mp4", 100, 100)
        self.series.subs[0]["new"] = {"Show/Show.S01E02.mp4": server.time.time()}
        server.delete_from_library("Show/Show.S01E02.mp4")
        self.series.prefetch_new(server.load_progress())
        self.assertEqual(self.grabs.queue, [])
        self.assertEqual(self.series.new_ids(server.load_progress()), {})

    def test_an_episode_that_downloads_again_is_erased_and_stays_watched(self):
        server.save_progress("Show/Show.S01E01.mp4", 5990, 6000)
        self.assertFalse(server.delete_from_library("Show/Show.S01E01.mp4")["restorable"])
        self.assertEqual(server.bin_list(), [])
        self.assertTrue(self.library()["Show/Show.S01E01.mp4"])  # listed as not downloaded
        self.assertTrue(series.is_watched(server.load_progress()["Show/Show.S01E01.mp4"]))
        self.assertIn("Show/folder.jpg", self.files())
        self.assertEqual(len(self.series.subs), 1)

    def test_an_episode_the_user_put_there_goes_to_the_bin(self):
        self.assertTrue(server.delete_from_library("Show/S09E09.mp4")["restorable"])
        self.assertTrue(server.delete_from_library("Show 2/a.S01E01.mp4")["restorable"])
        self.assertIn("Show 2/a.S01E02.mp4", self.files())

    def test_an_episode_its_voice_over_no_longer_has_goes_to_the_bin(self):
        self.series.subs[0]["voice"] = "Gone"                    # listed, but playing it cannot download it again
        self.assertTrue(server.delete_from_library("Show/Show.S01E01.mp4")["restorable"])

    def test_a_whole_series(self):
        for i in ("Show/Show.S01E01.mp4", "Show/Show.S01E02.mp4", "Show/S09E09.mp4", "Show 2/a.S01E01.mp4"):
            server.save_progress(i, 5990, 6000)
        self.series.prefetch(["Show/Show.S01E02.mp4"])
        self.assertTrue(server.delete_from_library(show="Show")["restorable"])
        self.assertEqual((self.series.subs, self.grabs.queue), ([], []))
        self.assertEqual({f for f in self.files() if f.startswith("Show/")}, set())
        self.assertFalse(os.path.exists(os.path.join(self.inputs, "Show")))
        self.assertTrue({"Show 2/a.S01E01.mp4", "Show 2/a.S01E02.mp4", "Show 2/folder.jpg", "Film.mp4"} <= self.files())
        # the user's own file waits in the bin with its place; the downloaded one is erased, the rest forgotten
        self.assertEqual(set(server.load_progress()), {"Show/S09E09.mp4", "Show 2/a.S01E01.mp4"})
        entry, = server.bin_list()
        server.restore_from_bin(entry["id"])
        self.assertEqual({f for f in self.files() if f.startswith("Show/")}, {"Show/S09E09.mp4", "Show/folder.jpg"})

    def test_a_series_with_nothing_on_disk_is_removed_too(self):
        for f in ("Show/Show.S01E01.mp4", "Show/Show.S01E01.json", "Show/S09E09.mp4"):
            os.remove(os.path.join(self.inputs, f))
        self.assertFalse(server.delete_from_library(show="Show")["restorable"])
        self.assertEqual(self.series.subs, [])
        self.assertFalse(os.path.exists(os.path.join(self.inputs, "Show")))

    def test_a_running_download_is_cancelled(self):
        job = grab.Job(self.grabs, {"key": "k", "url": "u", "name": "New.mp4", "total": 100, "status": "downloading",
                                    "meta": {"title": "New"}})
        self.grabs.jobs["k"] = job
        self.assertIn("New.mp4", self.library())                 # its start is not in yet
        self.assertFalse(server.delete_from_library("New.mp4")["restorable"])
        self.assertEqual(self.grabs.jobs, {})
        job = self.grabs.jobs["k"] = grab.Job(self.grabs, dict(job.state(), status="downloading"))
        os.makedirs(self.grabs.dir, exist_ok=True)
        open(job.part, "wb").close()
        self.grabs.link(job)                                     # half in, can be played already
        self.assertFalse(server.delete_from_library("New.mp4")["restorable"])
        self.assertFalse(os.path.exists(job.part) or os.path.lexists(job.dest))
        self.assertEqual((self.grabs.jobs, server.bin_list()), ({}, []))

    def test_only_what_the_library_lists(self):
        before = self.files()
        for bad in ("", "nope.mp4", "../s.json", "folder.jpg", "Show/folder.jpg", "Show", "Film.json", "Show/Show.S01E02.mp4"):
            with self.assertRaises(ValueError, msg=bad):
                server.delete_from_library(bad)
        for bad in ("Sho", "..", "", None):
            with self.assertRaises(ValueError, msg=bad):
                server.delete_from_library(show=bad)
        self.assertEqual(self.files(), before)

    def test_over_http(self):
        httpd = server.Server(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def call(method, path, body=None, **headers):
            c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
            c.request(method, path, json.dumps(body) if body is not None else None, headers)
            r = c.getresponse()
            text = r.read()
            c.close()
            return r.status, text

        lib = json.loads(call("GET", "/api/library")[1])
        self.assertEqual(lib["delete"], {"free": self.free, "low": False, "keep_days": 3})
        again = {i["id"]: i.get("again") for i in lib["items"]}
        self.assertEqual((again["Show/Show.S01E01.mp4"], again["Film.mp4"]), (True, False))
        with mock.patch.object(server, "client_ok", side_effect=lambda a, m, p: m == "GET"), \
             mock.patch.object(server, "may_delete", return_value=False):
            self.assertNotIn("delete", json.loads(call("GET", "/api/library")[1]))      # a phone sees no button
            self.assertEqual(call("POST", "/api/library/delete", {"id": "Film.mp4"})[0], 403)
        self.assertEqual(call("POST", "/api/library/delete", {"id": "Film.mp4"}, Origin="http://evil.example")[0], 403)
        self.assertEqual(call("POST", "/api/library/delete", {"id": "../s.json"})[0], 400)
        self.assertEqual(call("POST", "/api/library/delete", {})[0], 400)
        self.assertIn("Film.mp4", self.files())
        self.assertEqual(call("POST", "/api/library/delete", {"id": "Film.mp4"})[0], 200)
        self.assertNotIn("Film.mp4", self.files())
        entry, = json.loads(call("GET", "/api/trash")[1])["items"]
        self.assertEqual(call("GET", "/media/.trash/%s/files/Film.mp4" % entry["id"])[0], 404)   # deleted is not served
        self.assertEqual(call("POST", "/api/trash/restore", {"id": entry["id"]})[0], 200)
        self.assertIn("Film.mp4", self.files())
        self.assertEqual(call("POST", "/api/trash/restore", {"id": "../../x"})[0], 404)
        server.save_progress("Show/Show.S01E01.mp4", 5990, 6000)
        server.save_progress("Other.mp4", 5990, 6000)
        for i in ("Show/Show.S01E01.mp4", "Other.mp4"):          # on the Mac: no bin, as before
            self.assertEqual(call("POST", "/api/delete", {"id": i})[0], 200)
        self.assertEqual(set(server.load_progress()), {"Show/Show.S01E01.mp4"})   # an episode that comes back stays watched
        self.assertEqual(server.bin_list(), [])


if __name__ == "__main__":
    unittest.main()
