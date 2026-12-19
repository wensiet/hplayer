"""python3 test_hplayer.py"""
import unittest

import server


class ClientOk(unittest.TestCase):
    def test_loopback_manages(self):
        for method, path in (("GET", "/admin"), ("POST", "/api/delete"), ("POST", "/api/grab")):
            self.assertTrue(server.client_ok("127.0.0.1", method, path))

    def test_lan_only_watches(self):
        lan = "192.168.0.50"
        for method, path in (("GET", "/"), ("GET", "/api/library"), ("GET", "/media/Show/a.mp4"),
                             ("GET", "/file/a.jpg"), ("GET", "/subs/a.srt"), ("GET", "/api/remote/poll"),
                             ("POST", "/api/progress"), ("POST", "/api/remote/status")):
            self.assertTrue(server.client_ok(lan, method, path), path)
        for method, path in (("GET", "/admin"), ("GET", "/api/downloads"), ("GET", "/api/info"),
                             ("GET", "/api/remote/status"), ("GET", "/static/admin.html"),
                             ("POST", "/api/grab"), ("POST", "/api/delete"), ("POST", "/api/upload"),
                             ("POST", "/api/import"), ("POST", "/api/series/add"), ("POST", "/api/tv/open"),
                             ("POST", "/api/library"), ("POST", "/media/a.mp4")):
            self.assertFalse(server.client_ok(lan, method, path), path)


if __name__ == "__main__":
    unittest.main()
