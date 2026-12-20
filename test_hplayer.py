"""python3 test_hplayer.py"""
import json
import os
import tempfile
import unittest
from unittest import mock

import grab
import playlist
import series
import server
import tv


class ClientOk(unittest.TestCase):
    def test_loopback_manages(self):
        for method, path in (("GET", "/admin"), ("POST", "/api/delete"), ("POST", "/api/grab")):
            self.assertTrue(server.client_ok("127.0.0.1", method, path))

    def test_lan_only_watches(self):
        lan = "192.168.0.50"
        for method, path in (("GET", "/"), ("GET", "/api/library"), ("GET", "/media/Show/a.mp4"),
                             ("GET", "/file/a.jpg"), ("GET", "/subs/a.srt"), ("GET", "/api/remote/poll"),
                             ("POST", "/api/progress"), ("POST", "/api/remote/status"),
                             ("GET", "/api/recs"), ("POST", "/api/recs/hide"), ("GET", "/favicon.png")):
            self.assertTrue(server.client_ok(lan, method, path), path)
        for method, path in (("GET", "/admin"), ("GET", "/api/downloads"), ("GET", "/api/info"),
                             ("GET", "/api/remote/status"), ("GET", "/static/admin.html"),
                             ("POST", "/api/grab"), ("POST", "/api/delete"), ("POST", "/api/upload"),
                             ("POST", "/api/import"), ("POST", "/api/series/add"), ("POST", "/api/tv/open"),
                             ("POST", "/api/library"), ("POST", "/media/a.mp4"),
                             ("POST", "/api/recs/refresh"), ("POST", "/api/recs/history")):
            self.assertFalse(server.client_ok(lan, method, path), path)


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
                    "HINTS = {'frame': ['^https://fake.example/']}\n")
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

    def test_voice_gone_falls_back(self):
        self.assertEqual(self.eps("Renamed"), [(1, "Voice A"), (2, "Voice A"), (3, "Voice B")])

if __name__ == "__main__":
    unittest.main()
