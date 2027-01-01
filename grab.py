"""Server-side downloads of videos the Chrome extension (ext/) spots in a browser tab.

The extension sends the URL a site's player streams from. When that is an MP4 (directly, or an
on-the-fly HLS like ".../720.mp4:hls:seg-1-v1-a2.ts"), we fetch the MP4 itself in CHUNK-sized
Range requests on several connections into a sparse file:

    state/grabs/<key>.mp4.part   the file, full size from the start, filled in as chunks arrive
    state/grabs/<key>.json       url, metadata and which chunks are done (survives restarts)

As soon as the start of the file (ftyp + moov + the mdat header) is in, inputs/<Title>.mp4 becomes a
symlink to the .part file, so the TV can start watching. Workers always fetch from where the TV
is reading onwards (a seek moves them there); a read of a chunk that is not in yet waits for it.
When everything is in, the .part file replaces the symlink and the job is finished.

Links on these sites carry a token that expires after a few hours. A 403/404/410 pauses the job
("expired"); the extension sends the fresh link the next time the player is opened and the job
picks up where it stopped. Only the Python standard library is used.
"""

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

import playlist

CHUNK = 4 * 1024 * 1024
WORKERS = 4
CHUNK_DEADLINE = 90          # a chunk that trickles in slower than this is retried later
LAG_STREAK = 3               # failures in a row = "the CDN lags": try a fresh link, tell the user
# "stream": one long request from where the TV reads, written as it comes (measured on a player's CDN:
# 7.4 MB/s for one stream against 0.4 MB/s for 4 parallel 4 MB ranges of the same file at the same time);
# "chunks": WORKERS parallel range requests, the way it was before
MODE = os.environ.get("HPLAYER_GRAB_MODE", "stream")
STALL = 8                    # stream mode: no byte for this long = the stream died, reconnect from where it was
SEEK_AHEAD = 8               # stream mode: a reader this many chunks ahead of the stream gets a new stream
LAG_RETRY = 120              # at most one automatic fresh link per this many seconds
# A CDN node can be slow without failing. The site's player asks for a fresh link every time and
# their balancer hands out a free node, while we kept downloading from the node we got hours ago.
SLOW_BPS = float(os.environ.get("HPLAYER_SLOW_MBPS", "3")) * 1e6   # below this a series download is "slow"
SPEED_CHECK = 30             # seconds between speed checks
# downloads running at once before the queue starts another one: every download counts (the episode being
# watched, a film, the queue's own); 1 = the next episode starts only once the one before it is in. Parallel
# files hammered the CDN (the user's call). The episode the TV asks for never waits for the queue.
QUEUE_PARALLEL = max(1, int(os.environ.get("HPLAYER_QUEUE_PARALLEL", "1")))
SWITCH_FACTOR = 1.5          # after a switch, back to the old link if the new one is this much slower
WAIT = object()              # _pick: nothing to fetch right now, but not finished
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
QUALITIES = (2160, 1440, 1080, 720, 480, 360)
QUEUE_FILE = "queue.json"
VIDEO_EXT = (".mp4", ".m4v", ".mov", ".webm")
SUB_EXT = (".vtt", ".srt")
MAX_SUBS = 4 << 20           # bytes read of one subtitle file (a film's is about 100 KB)

HLS_MP4_RE = re.compile(r"^(.*?\.mp4):hls:(.*)$", re.I)          # CDN that cuts HLS from an MP4 on the fly
QUALITY_RE = re.compile(r"/(\d{3,4})\.mp4$", re.I)
AUDIO_RE = re.compile(r"-a(\d+)\b")


def series_folder(series):
    return re.sub(r'[\x00-\x1f/:\\]', "_", str(series)).strip(". ") or "series"


def series_rel(series, season, episode):
    """Where an episode lives inside inputs/: "Show/Show.S01E02.mp4" (the TV groups by folder)."""
    f = series_folder(series)
    return os.path.join(f, "%s.S%02dE%02d.mp4" % (f, int(season), int(episode)))


def normalize(url):
    """Player URL -> (mp4 url, audio track index or None). Raises ValueError if it isn't an MP4."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError("an http(s) link is needed")
    m = HLS_MP4_RE.match(url)
    if m:
        a = AUDIO_RE.search(m.group(2))
        return m.group(1), (int(a.group(1)) - 1 if a else None)
    if u.path.lower().endswith((".mp4", ".m4v")):
        return url, None
    raise ValueError("this is not an MP4 (plain HLS without an MP4 is not supported yet)")


def key_for(mp4_url):
    """Stable id of a video across expiring links: path without host, tokens and timestamps."""
    path = urlparse(mp4_url).path
    path = re.sub(r"/md5\([^)]*\)", "", path)
    path = re.sub(r"/[0-9a-f]{16,}:\d+(?::[^/]*)?(?=/)", "", path)   # /<hash>:<time>[:<token>]/
    return hashlib.sha1(path.encode()).hexdigest()[:16]


TUNNEL_NET = ipaddress.ip_network("198.18.0.0/15")   # what some VPN apps answer for every name; never a home device


def _public_ip(addr):
    ip = ipaddress.ip_address(addr.split("%")[0])
    return (ip.is_global and not ip.is_multicast) or (ip.version == 4 and ip in TUNNEL_NET)


def public_url(url):
    """http(s) and every address of the host is on the internet, not on this Mac or the home network."""
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        found = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except ValueError:            # a malformed URL or port
        return False
    return bool(found) and all(_public_ip(a[4][0]) for a in found)


# the address really connected to, before the request is sent: a DNS name can answer differently the second time
def _check_peer(conn):
    if not _public_ip(conn.sock.getpeername()[0]):
        conn.close()
        raise OSError("%s is not at a public address" % conn.host)


class _PublicHTTP(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        _check_peer(self)


class _PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        _check_peer(self)


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTP, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPS, req)


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(newurl):
            raise urllib.error.HTTPError(newurl, code, "redirect to a non-public address", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# no proxy: the peer would be the proxy, not the site
_public = urllib.request.build_opener(urllib.request.ProxyHandler({}), _PublicHTTPHandler, _PublicHTTPSHandler, _PublicRedirects)


def public_open(req, timeout=20):
    """urlopen() for a link a site gave us (source modules use it too): it may lead only to the internet, never
    to this Mac or the home network, redirects included. With a proxy configured the peer is the proxy, so
    there only the names are checked."""
    if not isinstance(req, urllib.request.Request):
        req = urllib.request.Request(req)
    if req.type not in ("http", "https"):
        raise urllib.error.URLError("an http(s) link is needed")
    if req.type in urllib.request.getproxies() and not urllib.request.proxy_bypass(req.host):
        if not public_url(req.full_url):
            raise urllib.error.URLError("%s is not at a public address" % req.host)
        return urllib.request.build_opener(_PublicRedirects).open(req, timeout=timeout)
    return _public.open(req, timeout=timeout)


def _own_device(url, referer):
    """A video on a device at home, from a page of that same device: the viewer opened it there themselves. Only
    an address or a name no website can own, or a site could name its own host and point it at the router."""
    try:
        host = urlparse(url).hostname or ""
        same = host and host == urlparse(referer or "").hostname
        if same and (host.endswith(".local") or "." not in host and ":" not in host):
            return True
        return bool(same and not _public_ip(host))
    except ValueError:            # a name, not an address
        return False


def _request(url, referer, start, end, timeout=30):
    headers = {"User-Agent": UA, "Accept": "*/*", "Range": "bytes=%d-%s" % (start, "" if end is None else end)}
    if referer:
        headers["Referer"] = referer
        o = urlparse(referer)
        headers["Origin"] = "%s://%s" % (o.scheme, o.netloc)
    get = urllib.request.urlopen if _own_device(url, referer) else public_open
    try:
        return get(urllib.request.Request(url, headers=headers), timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code != 400 or "Origin" not in headers:
            raise
        e.close()
        del headers["Origin"]     # a plain <video> sends none, and some CDNs answer 400 to one (seen live)
        return get(urllib.request.Request(url, headers=headers), timeout=timeout)


def remote_size(url, referer):
    """Total size via a 1-byte Range request, or None."""
    try:
        with _request(url, referer, 0, 0) as r:
            cr = r.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)$", cr)
            return int(m.group(1)) if m else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def probe(url, referer=None):
    """Which qualities exist for this video, with sizes. The URL's own quality is marked."""
    mp4, audio = normalize(url)
    m = QUALITY_RE.search(urlparse(mp4).path)
    out = []
    if not m:
        out.append({"q": None, "url": mp4, "size": remote_size(mp4, referer), "current": True})
    else:
        cur = int(m.group(1))
        cands = sorted(set(QUALITIES) | {cur}, reverse=True)
        res = {}

        def one(q):
            u = mp4[: mp4.rfind("/") + 1] + "%d.mp4" % q
            res[q] = (u, remote_size(u, referer))

        ts = [threading.Thread(target=one, args=(q,)) for q in cands]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        for q in cands:
            u, size = res[q]
            if size:
                out.append({"q": q, "url": u, "size": size, "current": q == cur})
    return {"key": key_for(mp4), "audio": audio, "variants": out}


def mp4_ready_offset(head):
    """Bytes needed from the start before a player can open the file (through the mdat header),
    or None if 'head' does not reach that far yet. Raises ValueError if moov is not at the start."""
    pos = 0
    while pos + 16 <= len(head):
        size, typ = struct.unpack(">I4s", head[pos:pos + 8])
        if size == 1:
            size = struct.unpack(">Q", head[pos + 8:pos + 16])[0]
        if typ == b"mdat":
            raise ValueError("moov is at the end of the file: it cannot be watched while downloading")
        if typ == b"moov":
            end = pos + size
            return end + 16
        if size < 8:
            raise ValueError("does not look like an MP4")
        pos += size
    return None


def sub_files(video):
    """The subtitles beside a video: [(title, path)], the one to show first in front. "Film.srt" (put there
    by hand) has the title ""; "Film.English.vtt" (downloaded with the video) has "English"."""
    folder, stem = os.path.split(os.path.splitext(video)[0])
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    for fn in names:
        root, ext = os.path.splitext(fn)
        if ext.lower() not in SUB_EXT:
            continue
        if root == stem:
            out.append(("", os.path.join(folder, fn)))
        elif root.startswith(stem + ".") and "." not in root[len(stem) + 1:] and \
                not any(os.path.lexists(os.path.join(folder, root + e)) for e in VIDEO_EXT):   # another video's own
            out.append((root[len(stem) + 1:], os.path.join(folder, fn)))
    return sorted(out, key=lambda s: (s[0] != "", not s[0].lower().startswith("рус"), s[0], not s[1].lower().endswith(".vtt")))


def remove_downloaded_subs(video):
    for title, path in sub_files(video):
        if title:
            try:
                os.remove(path)
            except OSError:
                pass


def read_sidecar(video):
    """The .json next to a video file (title, voice, ...), {} without one."""
    try:
        with open(os.path.splitext(video)[0] + ".json", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_sidecar(video, meta):
    path = os.path.splitext(video)[0] + ".json"
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(path + ".tmp", path)


class Expired(Exception):
    pass


class WrongFile(Exception):
    """The CDN answered with a different file (another size) than the one being downloaded."""
    pass


class Job:
    def __init__(self, mgr, st):
        self.mgr = mgr
        self.key = st["key"]
        self.url = st["url"]
        self.referer = st.get("referer")
        self.meta = st.get("meta") or {}
        self.name = st["name"]                       # path inside inputs/, e.g. "Charade (1963).mp4"
        self.total = st.get("total")
        self.ready = st.get("ready")                 # bytes needed before the file is playable
        self.linked = bool(st.get("linked"))
        self.status = st.get("status") or "queued"
        self.error = st.get("error")
        self.created = st.get("created") or time.time()
        self.source = st.get("source")               # {embed, page, data, quality, voice, season, episode}
        self.page = st.get("page")                   # the site page the video was grabbed from
        self.lag_since = None                        # CDN keeps failing since then (None: fine)
        self._lag_try = 0.0
        self._resolved_at = 0.0
        n = self.nchunks
        bits = st.get("done") or ""
        self.done = bytearray(1 if i < len(bits) and bits[i] == "1" else 0 for i in range(n))
        self.cursor = 0
        self.cond = threading.Condition()
        self.workers = []
        self.speed = 0.0
        self.note = None                             # e.g. "CDN not answering, attempt 2/6"
        self.fails = {}                              # chunk -> failed attempts
        self.retry_at = {}                           # chunk -> don't retry before this time
        self.streak = 0                              # failures in a row, any chunk
        self._bytes = 0
        self._t0 = time.time()
        self._saved = 0.0
        self._restart = False

    # -- paths
    @property
    def part(self):
        return os.path.join(self.mgr.dir, self.key + ".mp4.part")

    @property
    def dest(self):
        return os.path.join(self.mgr.inputs, self.name)

    @property
    def nchunks(self):
        return (self.total + CHUNK - 1) // CHUNK if self.total else 0

    def have(self):
        n = self.nchunks
        if not n:
            return 0
        full = sum(1 for i in range(n) if self.done[i] == 1)
        if self.done[n - 1] == 1:
            full -= 1
            return full * CHUNK + (self.total - (n - 1) * CHUNK)
        return full * CHUNK

    def state(self):
        return {"key": self.key, "url": self.url, "referer": self.referer, "meta": self.meta,
                "name": self.name, "total": self.total, "ready": self.ready, "linked": self.linked,
                "status": self.status, "error": self.error, "created": self.created, "source": self.source,
                "page": self.page, "done": "".join("1" if b == 1 else "0" for b in self.done)}

    def info(self):
        return {"key": self.key, "id": self.name.replace(os.sep, "/"), "title": self.meta.get("title") or self.name,
                "status": self.status, "error": self.error, "have": self.have(), "total": self.total,
                "speed": round(self.speed), "streamable": self.linked, "created": self.created,
                "note": self.note, "series": bool(self.source),
                "lag": self.lag_since is not None and self.status == "downloading", "page": self.page_url}

    @property
    def page_url(self):
        return self.page or (self.source or {}).get("page")

    def lagging(self):
        """The CDN keeps failing: for a series episode ask the player for a fresh link right away
        (often another CDN node). The UIs show the page link so the user can refresh it by hand."""
        now = time.time()
        with self.cond:
            if self.lag_since is None:
                self.lag_since = now
            if not self.source or now - self._lag_try < LAG_RETRY:
                return
            self._lag_try = now
        threading.Thread(target=self.mgr.swap_link, args=(self,), daemon=True).start()

    def new_url(self, url):
        """Swap in a fresh link while downloading: stuck chunks are retried now, not after the pause."""
        with self.cond:
            changed = url != self.url
            self.url = url
            self._restart = changed   # stream mode: reconnect with the new link at once
            self.retry_at = {}
            self.streak = 0
            self.cond.notify_all()
        return changed

    def save(self, force=False):
        if self.status == "cancelled":
            return
        now = time.time()
        if not force and now - self._saved < 5:
            return
        self._saved = now
        path = os.path.join(self.mgr.dir, self.key + ".json")
        with self.cond:
            st = self.state()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, path)

    # -- lifecycle
    def start(self):
        with self.cond:
            if self.status in ("done", "cancelled") or any(t.is_alive() for t in self.workers):
                return
            self.status, self.error = "downloading", None
            self.fails, self.retry_at, self.streak = {}, {}, 0
            for i in range(self.nchunks):
                if self.done[i] == 2:
                    self.done[i] = 0
            if MODE == "stream":
                self.workers = [threading.Thread(target=self._stream, daemon=True, name="grab-%s" % self.key)]
            else:
                self.workers = [threading.Thread(target=self._worker, daemon=True, name="grab-%s-%d" % (self.key, i))
                                for i in range(WORKERS if self.total else 1)]
        for t in self.workers:
            t.start()

    def _set(self, status, error=None):
        with self.cond:
            if self.status in ("done", "cancelled"):
                return
            self.status, self.error = status, error
            self.cond.notify_all()
        self.save(force=True)

    def _fetch(self, start, end, attempts=6):
        """Bytes [start, end] of the remote file. Retries network trouble, raises Expired on 403/404/410."""
        delay, err = 2, None
        for attempt in range(attempts):
            t0 = time.time()
            try:
                with _request(self.url, self.referer, start, end) as r:
                    if r.status != 206 and not (r.status == 200 and start == 0):
                        raise ValueError("the server does not support Range (HTTP %d)" % r.status)
                    total = None
                    m = re.search(r"/(\d+)$", r.headers.get("Content-Range") or "")
                    if m:
                        total = int(m.group(1))
                    elif r.status == 200:
                        total = int(r.headers.get("Content-Length") or 0) or None
                    if total is not None and self.total and total != self.total:
                        raise WrongFile("the CDN gave a %d-byte file instead of %d" % (total, self.total))
                    buf = bytearray()
                    want = end - start + 1
                    while len(buf) < want:
                        b = r.read(min(256 * 1024, want - len(buf)))
                        if not b:
                            break
                        buf += b
                        self._count(len(b))
                        if time.time() - t0 > CHUNK_DEADLINE:
                            raise OSError("a chunk takes longer than %d s" % CHUNK_DEADLINE)
                    if len(buf) < want and (total is None or start + len(buf) < total):
                        raise OSError("cut off at %d of %d bytes" % (len(buf), want))
                    if not self.fails:
                        self.note = None
                    return bytes(buf), total
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404, 410):
                    raise Expired("the link expired (HTTP %d)" % e.code)
                err = e
            except (urllib.error.URLError, OSError) as e:
                err = e
            if self.status != "downloading":
                raise Expired("stopped")
            if attempt + 1 >= attempts:
                break
            self.note = "CDN not answering (%s), attempt %d/%d" % (str(err)[:60], attempt + 2, attempts)
            print("hplayer: grab %s: %s" % (self.key, self.note))
            self.lagging()
            time.sleep(delay)
            delay = min(delay * 2, 30)
        raise OSError("cannot download: %s" % err)

    def _count(self, n):
        self._bytes += n
        dt = time.time() - self._t0
        if dt >= 2:
            self.speed = self._bytes / dt
            self._bytes, self._t0 = 0, time.time()

    def _init_file(self):
        """First chunk: learn the size, create the sparse file."""
        data, total = self._fetch(0, CHUNK - 1)
        if not total:
            raise ValueError("the server did not say the file size")
        with open(self.part, "wb") as f:
            f.truncate(total)
            f.write(data)
        with self.cond:
            self.total = total
            self.done = bytearray(self.nchunks)
            self.done[0] = 1
            self.lag_since = None
        self.save(force=True)
        self._check_ready()

    def _pick(self):
        """Next chunk to fetch (from where the TV reads onwards), WAIT if the rest is in flight or
        backing off, None when everything is in."""
        now = time.time()
        with self.cond:
            n = self.nchunks
            pending = False
            for i in list(range(self.cursor, n)) + list(range(0, min(self.cursor, n))):
                if self.done[i] == 1:
                    continue
                pending = True
                if self.done[i] == 0 and self.retry_at.get(i, 0) <= now:
                    self.done[i] = 2
                    return i
            return WAIT if pending else None

    def _stream(self):
        """Stream mode: one request from the first missing chunk at or after where the reader is,
        open-ended, written as it arrives; a chunk counts once all of it is in. Reconnects at once when
        the stream stalls, when it reaches a chunk that is in already, or when the reader jumps away."""
        fd, fails = None, 0
        resume = None   # the byte a dead stream got to: the next one goes on from there, not from its chunk's start
        # Where the CDN's redirector sent the last stream: reconnect straight there. The redirector itself
        # hangs now and then (seen: 20-25 s with no answer while its node streamed at 5 MB/s).
        node, node_url, node_fails = None, None, 0
        try:
            while self.status == "downloading":
                with self.cond:
                    if self.total:
                        n = self.nchunks
                        order = list(range(self.cursor, n)) + list(range(0, min(self.cursor, n)))
                        i = next((c for c in order if self.done[c] != 1), None)
                        if i is None:
                            break
                    else:
                        i = 0
                    self._restart = False
                start = resume if resume is not None and resume // CHUNK == i and resume > i * CHUNK else i * CHUNK
                resume = None
                pos = start
                if node_url != self.url:   # a fresh link: its node is not known yet
                    node, node_url, node_fails = None, self.url, 0
                try:
                    with _request(node or self.url, self.referer, start, None, STALL) as r:
                        final = r.geturl()
                        if final and final != self.url:
                            node = final
                        if r.status != 206 and not (r.status == 200 and start == 0):
                            raise ValueError("the server does not support Range (HTTP %d)" % r.status)
                        m = re.search(r"/(\d+)$", r.headers.get("Content-Range") or "")
                        total = int(m.group(1)) if m else int(r.headers.get("Content-Length") or 0) or None
                        if not total:
                            raise ValueError("the server did not say the file size")
                        if self.total and total != self.total:
                            raise WrongFile("the CDN gave a %d-byte file instead of %d" % (total, self.total))
                        if not self.total:
                            with open(self.part, "wb") as f:
                                f.truncate(total)
                            with self.cond:
                                self.total = total
                                self.done = bytearray(self.nchunks)
                        if fd is None:
                            fd = os.open(self.part, os.O_WRONLY)
                        while self.status == "downloading":
                            b = r.read(256 * 1024)
                            if not b:
                                break
                            os.pwrite(fd, b, pos)
                            pos += len(b)
                            self._count(len(b))
                            if fails or node_fails:
                                fails = node_fails = 0
                                self.note = None
                            # every chunk the stream has passed in full is in
                            while i < self.nchunks and pos >= min(self.total, (i + 1) * CHUNK):
                                with self.cond:
                                    self.done[i] = 1
                                    self.streak = 0
                                    self.lag_since = None
                                    self.cond.notify_all()
                                if not self.linked:
                                    self._check_ready()
                                self.save()
                                i += 1
                                if i < self.nchunks and self.done[i] == 1:
                                    break   # caught up with what is in: start again at the next gap
                            if i >= self.nchunks or self.done[i] == 1 or self._restart:
                                break
                            c = self.cursor
                            if (c < i and self.done[c] != 1) or c > i + SEEK_AHEAD:
                                break       # the reader jumped away: follow it
                except urllib.error.HTTPError as e:
                    if e.code in (401, 403, 404, 410):
                        raise Expired("the link expired (HTTP %d)" % e.code)
                    err = e
                except WrongFile as e:
                    err = e
                except (urllib.error.URLError, OSError) as e:
                    err = e
                else:
                    continue
                if pos > start:
                    resume = pos   # what came is on disk: the next stream starts after it
                elif node:
                    node_fails += 1
                    if node_fails >= 2:   # the node itself is gone: ask the redirector again
                        node, node_fails = None, 0
                fails += 1
                with self.cond:
                    self.streak += 1
                self.note = "the CDN stalled (%s), reconnecting from %d MB, attempt %d" % (str(err)[:50], start >> 20, fails)
                print("hplayer: grab %s: %s" % (self.key, self.note))
                if fails >= LAG_STREAK:
                    self.lagging()
                if fails >= 40:
                    raise OSError("the CDN does not give the file: %s" % err)
                time.sleep(0 if fails < 3 else min(2 ** (fails - 3), 20))
        except Expired as e:
            if self.status == "downloading":
                self._set("expired", str(e))
                if self.source:
                    threading.Thread(target=self.mgr.reresolve, args=(self,), daemon=True).start()
            return
        except (OSError, ValueError) as e:
            self._set("error", str(e))
            return
        finally:
            if fd is not None:
                os.close(fd)
        self._maybe_finish()

    def _worker(self):
        try:
            if not self.total:
                self._init_file()
                with self.cond:  # the rest of the workers
                    extra = [threading.Thread(target=self._worker, daemon=True) for _ in range(WORKERS - 1)]
                    self.workers += extra
                for t in extra:
                    t.start()
            fd = os.open(self.part, os.O_WRONLY)
            try:
                while self.status == "downloading":
                    i = self._pick()
                    if i is None:
                        break
                    if i is WAIT:
                        time.sleep(1)
                        continue
                    start = i * CHUNK
                    end = min(self.total, start + CHUNK) - 1
                    try:
                        data, _ = self._fetch(start, end, attempts=1)
                    except WrongFile as e:
                        # never mix chunks of two files/encodes: back off a little like on a CDN error
                        with self.cond:
                            self.done[i] = 0
                            self.fails[i] = self.fails.get(i, 0) + 1
                            self.retry_at[i] = time.time() + min(5 * 2 ** (self.fails[i] - 1), 120)
                            self.streak += 1
                            self.note = str(e)
                            lag = self.streak >= LAG_STREAK
                        print("hplayer: grab %s: %s" % (self.key, e))
                        if lag:
                            self.lagging()
                        continue
                    except OSError as e:
                        # this chunk is stuck (the CDN sometimes hangs on a range it hasn't cached):
                        # put it aside with a growing pause and keep fetching the others
                        with self.cond:
                            self.done[i] = 0
                            self.fails[i] = self.fails.get(i, 0) + 1
                            self.retry_at[i] = time.time() + min(5 * 2 ** (self.fails[i] - 1), 120)
                            self.streak += 1
                            stuck = self.fails[i] >= 15 or self.streak >= 40
                        self.note = ("the CDN does not give a part of the file yet (it happens at the start, while it warms its cache), "
                                     "trying on: chunk at %d MB, attempt %d" % (start >> 20, self.fails[i]))
                        print("hplayer: grab %s: %s" % (self.key, self.note))
                        if self.streak >= LAG_STREAK:
                            self.lagging()
                        if stuck:
                            raise OSError("the CDN does not give the file: %s" % e)
                        continue
                    except BaseException:
                        with self.cond:
                            self.done[i] = 0
                        raise
                    os.pwrite(fd, data, start)
                    with self.cond:
                        self.done[i] = 1
                        self.streak = 0
                        self.lag_since = None
                        self.fails.pop(i, None)
                        self.retry_at.pop(i, None)
                        if not self.fails:
                            self.note = None
                        self.cond.notify_all()
                    if not self.linked:
                        self._check_ready()
                    self.save()
            finally:
                os.close(fd)
            self._maybe_finish()
        except Expired as e:
            if self.status == "downloading":
                self._set("expired", str(e))
                if self.source:
                    threading.Thread(target=self.mgr.reresolve, args=(self,), daemon=True).start()
        except (OSError, ValueError) as e:
            self._set("error", str(e))

    def _check_ready(self):
        if self.linked:
            return
        with self.cond:
            if self.ready is None:
                upto = 0
                while upto < self.nchunks and self.done[upto] == 1:
                    upto += 1
                with open(self.part, "rb") as f:
                    head = f.read(min(self.total, upto * CHUNK))
                try:
                    self.ready = mp4_ready_offset(head)
                except ValueError:                    # moov at the end: playable only when complete
                    self.ready = self.total
                if self.ready is None:
                    return
            need = (min(self.ready, self.total) + CHUNK - 1) // CHUNK
            if any(self.done[i] != 1 for i in range(need)):
                return
        self.mgr.link(self)

    def _maybe_finish(self):
        with self.cond:
            if self.status != "downloading" or not self.nchunks or any(b != 1 for b in self.done):
                return
            self.status = "done"
            self.cond.notify_all()
        if not self.linked:
            self.mgr.link(self)
        self.mgr.finish(self)
        if self.mgr.on_done:
            self.mgr.on_done()

    # -- readers (the HTTP server)
    def wait_available(self, pos, want, timeout):
        """Block until byte 'pos' is downloaded; return how many bytes from pos can be read now
        (<= want), or 0 on timeout. Moves the download cursor to where the reader is."""
        if self.status == "done":
            return want
        i = pos // CHUNK
        deadline = time.time() + timeout
        with self.cond:
            self.cursor = i
            self.retry_at.pop(i, None)   # the TV needs it now: no backoff for this one
            while self.done[i] != 1:
                if self.status == "done":
                    return want
                left = deadline - time.time()
                if left <= 0:
                    return 0
                self.cond.wait(min(1.0, left))
            end, j = pos, i
            while j < self.nchunks and self.done[j] == 1 and end < pos + want:
                end = min((j + 1) * CHUNK, self.total)
                j += 1
            return min(want, end - pos)


class Grabber:
    on_done = None               # f(): a download is complete and in the library

    def __init__(self, grab_dir, inputs):
        self.dir = grab_dir
        self.inputs = inputs
        self.jobs = {}
        self.lock = threading.Lock()
        self.queue = []          # series episodes waiting their turn, see enqueue()
        self.queue_note = None
        self.wake = threading.Event()
        self.cookie_for = lambda url: None   # the viewer's cookies for a site (server.site_cookie)
        self.on_stale = None     # f(src) -> bool: try to get a fresh player link (series.Series.reopen)
        os.makedirs(self.dir, exist_ok=True)

    def load(self):
        for fn in sorted(os.listdir(self.dir)):
            if not fn.endswith(".json") or fn == QUEUE_FILE:
                continue
            try:
                with open(os.path.join(self.dir, fn), encoding="utf-8") as f:
                    st = json.load(f)
                job = Job(self, st)
            except (OSError, ValueError, KeyError) as e:
                print("hplayer: bad grab state %s: %s" % (fn, e))
                continue
            if job.status in ("done", "cancelled"):
                continue
            if job.total and not os.path.exists(job.part):
                job.total, job.done, job.ready = None, bytearray(), None
            self.jobs[job.key] = job
            job.start()
            if not any(t for t, _p in sub_files(job.dest)):   # stopped before they came
                self.fetch_subs(job)
            if job.source:      # links from hours ago point at whatever node was free then: ask again
                threading.Thread(target=self.swap_link, args=(job,), daemon=True).start()
        threading.Thread(target=self._speed_loop, daemon=True, name="grab-speed").start()
        if self.jobs:
            print("hplayer: resuming %d download(s) from the browser extension" % len(self.jobs))
        try:
            with open(os.path.join(self.dir, QUEUE_FILE), encoding="utf-8") as f:
                self.queue = json.load(f)
        except (OSError, ValueError):
            self.queue = []
        threading.Thread(target=self._pump_loop, daemon=True, name="grab-queue").start()

    def _unique_name(self, meta):
        title = re.sub(r'[/\\]', "_", str(meta.get("title") or "video"))
        base = title + (" (%s)" % meta["year"] if meta.get("year") and str(meta["year"]) not in title else "")
        if meta.get("series") and meta.get("season") is not None and meta.get("episode") is not None:
            name = series_rel(meta["series"], meta["season"], meta["episode"])
            if not os.path.lexists(os.path.join(self.inputs, name)) and name not in {j.name for j in self.jobs.values()}:
                return name
            base = name[:-4]
        base = re.sub(r'[\x00-\x1f:\\]', "_", base).strip(". ") or "video"
        taken = {j.name for j in self.jobs.values()}
        name, n = base + ".mp4", 2
        while os.path.lexists(os.path.join(self.inputs, name)) or name in taken:
            name, n = "%s [%d].mp4" % (base, n), n + 1
        root = os.path.realpath(self.inputs)
        if not os.path.realpath(os.path.join(root, name)).startswith(root + os.sep):
            raise ValueError("bad name: %r" % name)
        return name

    def add(self, url, referer, meta, poster=None, source=None, page=None):
        mp4, audio = normalize(url)
        key = key_for(mp4)
        if audio is not None and "audio" not in meta:
            meta["audio"] = audio
        with self.lock:
            job = self.jobs.get(key)
            if job and job.status not in ("done", "cancelled"):
                job.new_url(mp4)
                job.referer, job.page = referer or job.referer, page or job.page
                if job.status in ("expired", "error"):
                    job.start()
                return job, False
            meta = {k: v for k, v in meta.items() if v not in (None, "")}
            job = Job(self, {"key": key, "url": mp4, "referer": referer, "meta": meta,
                             "name": self._unique_name(meta), "source": source, "page": page})
            self.jobs[key] = job
        if poster and isinstance(poster, str) and os.path.exists(poster):   # a file: copy it
            with open(poster, "rb") as f:
                poster = (f.read(), os.path.splitext(poster)[1])
        if poster:
            data, ext = poster
            with open(os.path.join(self.dir, key + ext), "wb") as f:
                f.write(data)
        job.save(force=True)
        job.start()
        self.fetch_subs(job)
        return job, True

    def fetch_subs(self, job):
        """Every subtitle file the player has for this video, next to it. In the background: the video
        does not wait for them, and a video without them is still a video."""
        if job.source or job.meta.get("embed"):
            threading.Thread(target=self._fetch_subs, args=(job,), daemon=True, name="subs-%s" % job.key).start()

    def _fetch_subs(self, job, tries=3):
        for n in range(tries):
            try:
                got = self._read_subs(job)
                break
            except (OSError, ValueError, KeyError) as e:
                print("hplayer: subtitles for %s: %s" % (job.name, str(e)[:120]))
                if n + 1 == tries:
                    return
                time.sleep(5 * (n + 1))
        with job.cond:            # not after a cancel: it has cleaned up already
            if job.status == "cancelled" or not got:
                return
            base = os.path.splitext(job.dest)[0]
            os.makedirs(os.path.dirname(base), exist_ok=True)
            for title, body in got:
                path = "%s.%s%s" % (base, title, ".vtt" if body.lstrip(b"\xef\xbb\xbf").startswith(b"WEBVTT") else ".srt")
                with open(path + ".tmp", "wb") as f:
                    f.write(body)
                os.replace(path + ".tmp", path)
        print("hplayer: subtitles for %s: %s" % (job.name, ", ".join(t for t, _b in got)))

    def _read_subs(self, job):
        """[(title, file content)] from the player."""
        src = job.source
        if src:
            embed, data, cookie = src["embed"], src["data"], src.get("cookie") or self.cookie_for(src["embed"])
        else:                     # a film: its voice-over is known by name only
            embed = job.meta["embed"]
            cookie = self.cookie_for(embed)
            voices = playlist.fetch(embed, job.page, cookie).get("voices") or []
            v = next((v for v in voices if v["title"] == job.meta.get("voice")), voices[0] if len(voices) == 1 else None)
            if not v:             # another voice-over's subtitles may be timed for another cut
                print("hplayer: subtitles for %s: the site lists no voice-over %r" % (job.name, job.meta.get("voice")))
                return []
            data = v["data"]
        out = []
        for s in playlist.subtitles(embed, data, cookie):
            title = re.sub(r"[^\w()+-]+", " ", s["title"]).strip()[:40] or "Subtitles"
            if not public_url(s["url"]):      # the page names it: it must not point into the home network
                print("hplayer: subtitles for %s: %r is not at a public address, skipped" % (job.name, title))
                continue
            req = urllib.request.Request(s["url"], headers={"User-Agent": UA, "Referer": job.page_url or embed})
            with public_open(req, timeout=20) as r:
                body = r.read(MAX_SUBS)
            if b"-->" in body:    # an error page is not subtitles
                out.append((title, body))
        return out

    def refresh(self, url, referer=None):
        """A fresh link for a video we already download: swap it in and resume if it was stuck."""
        try:
            mp4, _ = normalize(url)
        except ValueError:
            return None
        key = key_for(mp4)
        job = self.jobs.get(key)
        if not job or job.status in ("done", "cancelled"):
            return None
        if job.total and remote_size(mp4, referer) != job.total:
            print("hplayer: grab %s: fresh link is another file, keeping the current one" % job.key)
            return None
        if job.new_url(mp4):
            print("hplayer: grab %s: fresh link from the browser" % job.key)
        job.referer = referer or job.referer
        if job.status in ("expired", "error"):
            job.start()
        job.save(force=True)
        return job

    def link(self, job):
        """Start of the file is in: make it visible in the library."""
        with self.lock:
            if job.linked:
                return
            dest = job.dest
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if not os.path.lexists(dest):
                os.symlink(job.part, dest)
            base = os.path.splitext(dest)[0]
            meta = {k: job.meta[k] for k in ("title", "series", "season", "episode", "year", "description", "audio", "voice", "embed")
                    if job.meta.get(k) not in (None, "")}
            if job.page and not job.source:
                meta["page"] = job.page          # a film: where its other voice-overs are
            old = read_sidecar(dest)
            if old:                              # written by hand or by an earlier download: only the voice is news
                meta = dict(old, voice=meta["voice"]) if meta.get("voice") else None
            if meta:
                write_sidecar(dest, meta)
            for ext in (".jpg", ".png", ".webp"):
                p = os.path.join(self.dir, job.key + ext)
                if os.path.exists(p):
                    os.replace(p, base + ext)
            job.linked = True
        job.save(force=True)
        print("hplayer: grab playable now:", job.name)

    def finish(self, job):
        dest = job.dest
        if os.path.islink(dest) and os.path.realpath(dest) == os.path.realpath(job.part):
            os.replace(job.part, dest)   # open readers keep their fd
        elif not os.path.lexists(dest):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(job.part, dest)
        job.save(force=True)
        try:
            os.remove(os.path.join(self.dir, job.key + ".json"))
        except OSError:
            pass
        print("hplayer: grab finished:", job.name)
        self.wake.set()   # next episode in the queue

    def drop_series(self, folder):
        """A series is removed: forget its queued episodes and cancel its downloads in progress."""
        prefix = folder + os.sep
        with self.lock:
            self.queue = [q for q in self.queue if series_folder(q["series"]) != folder]
            self._save_queue()
            keys = [k for k, j in self.jobs.items() if j.name.startswith(prefix) and j.status not in ("done", "cancelled")]
        for k in keys:
            self.cancel(k)
        return len(keys)

    def cancel(self, key, delete=True):
        job = self.jobs.get(key)
        if not job:
            raise KeyError(key)
        with job.cond:
            job.status = "cancelled"
            job.cond.notify_all()
        if delete:
            for p in (job.part, os.path.join(self.dir, key + ".json")):
                try:
                    os.remove(p)
                except OSError:
                    pass
            if os.path.islink(job.dest):
                os.remove(job.dest)
            remove_downloaded_subs(job.dest)
        with self.lock:
            self.jobs.pop(key, None)

    def job_for(self, real):
        """The job writing this .part file, if any."""
        if not real.endswith(".mp4.part") or os.path.dirname(real) != os.path.realpath(self.dir):
            return None
        return self.jobs.get(os.path.basename(real)[: -len(".mp4.part")])

    def list(self):
        return sorted((j.info() for j in self.jobs.values()), key=lambda i: -i["created"])

    # -- series queue: episodes are fetched one after another, each with a fresh link from the player
    def _save_queue(self):
        path = os.path.join(self.dir, QUEUE_FILE)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.queue, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)

    def enqueue(self, embed, page, series, quality, episodes, poster=None, description=None, cookie=None):
        """episodes: [{season, episode, title, voice, data}] in watch order."""
        poster_path = None
        if poster:
            data, ext = poster
            poster_path = os.path.join(self.dir, "poster-%s%s" % (hashlib.sha1(series.encode()).hexdigest()[:10], ext))
            with open(poster_path, "wb") as f:
                f.write(data)
        with self.lock:
            have = {(q["series"], q["season"], q["episode"]) for q in self.queue}
            have |= {(j.meta.get("series"), j.meta.get("season"), j.meta.get("episode"))
                     for j in self.jobs.values() if j.status not in ("cancelled", "done")}   # done + gone: retention removed it
            added = 0
            for e in episodes:
                k = (series, int(e["season"]), int(e["episode"]))
                if k in have or os.path.lexists(os.path.join(self.inputs, series_rel(series, k[1], k[2]))):
                    continue
                self.queue.append({"embed": embed, "page": page, "series": series, "quality": int(quality),
                                   "season": k[1], "episode": k[2], "title": e.get("title"),
                                   "voice": e.get("voice"), "data": e["data"], "poster": poster_path,
                                   "description": description, "cookie": cookie})
                have.add(k)
                added += 1
            self._save_queue()
        self.wake.set()
        return added

    def clear_queue(self):
        with self.lock:
            self.queue = []
            self._save_queue()

    def refresh_embed(self, embed, page=None):
        """The player page was opened again: newer link for the queue and for series jobs of that video."""
        vid = playlist.video_prefix(embed)
        if not vid:
            return 0
        n = 0
        with self.lock:
            for q in self.queue:
                if q["embed"].startswith(vid):
                    q["embed"], q["page"] = embed, page or q["page"]
                    n += 1
            self._save_queue()
        for j in list(self.jobs.values()):
            if j.source and j.source["embed"].startswith(vid):
                j.source.update(embed=embed, page=page or j.source.get("page"))
                if j.status == "expired":
                    threading.Thread(target=self.reresolve, args=(j,), daemon=True).start()
                n += 1
        self.wake.set()
        return n

    def _fresh_url(self, src):
        """Fresh MP4 link for a queued/series item. If the stored 'data' no longer works, read the
        playlist again and find the same season/episode/voice."""
        try:
            return self._fresh_url_once(src)
        except (OSError, ValueError):
            if self.on_stale and self.on_stale(src):   # player page expired: reopened in Chrome, try again
                return self._fresh_url_once(src)
            raise

    def _fresh_url_once(self, src):
        # Ask twice before deciding a quality is missing: the balancer sometimes does not answer the
        # size check in time, and one timeout silently dropped a 1080p episode to 720p or 480p (seen live).
        size = lambda u: remote_size(u, None) or remote_size(u, None)
        try:
            return playlist.mp4_url(src["embed"], src["data"], src["quality"], size, src.get("cookie"))
        except (OSError, ValueError) as first:
            try:
                pl = playlist.fetch(src["embed"], src.get("page"), src.get("cookie"))
            except (OSError, ValueError):
                raise first
            for s in pl.get("seasons", []):
                for e in s["episodes"]:
                    if s["season"] == src["season"] and e["episode"] == src["episode"]:
                        # only the voice asked for: a playlist that came without it must not bring another one
                        want = src.get("voice")
                        v = next((v for v in e["voices"] if not want or v["title"] == want), None)
                        if v:
                            src["data"] = v["data"]
                            return playlist.mp4_url(src["embed"], v["data"], src["quality"], size, src.get("cookie"))
            raise first

    def fresh_same_file(self, job, tries=3):
        """A fresh link from the player to the same file as this download, or None. The CDN keeps two
        encodes of an episode at the same quality (live: 499 MB and 920 MB) and the balancer hands out
        either, so ask a few times; a link to the other encode must never be mixed into this file."""
        seen = []
        name = job.url.rsplit("/", 1)[-1]           # "1080.mp4": the same quality, never a fallback to a lower one
        for _ in range(tries):
            try:
                url, size = self._same_name_url(job, name)
            except (OSError, ValueError) as e:
                seen.append("no link (%s)" % str(e)[:40])
                continue
            if url == job.url:
                return None
            size = size or remote_size(url, job.referer)
            if size == job.total:
                return url
            seen.append("%s bytes" % size)
        print("hplayer: grab %s: no fresh link to the same file (%d bytes): %s"
              % (job.key, job.total or 0, ", ".join(seen)))
        return None

    def _same_name_url(self, job, name):
        """(url, size or None): a fresh link to the file called `name`, from the source's quality directory
        if it has one, else among the links it gives (those keep the file name and change only the token)."""
        src = job.source
        try:
            return playlist.resolve(src["embed"], src["data"]) + "/" + name, None
        except NotImplementedError:
            pass
        sizes = {}   # asked once: a lagging CDN may not answer a second time

        def size_of(u):
            if u.rsplit("/", 1)[-1] == name:
                sizes[u] = remote_size(u, job.referer)
                return sizes[u]
            return None
        url, _q = playlist.mp4_url(src["embed"], src["data"], src.get("quality") or 2160, size_of, src.get("cookie"))
        return url, sizes.get(url)

    def swap_link(self, job):
        """CDN lags on a series episode (or the server just started): a fresh link from the player,
        no Chrome involved, only to the same file (see fresh_same_file)."""
        if not job.total:
            return
        url = self.fresh_same_file(job)
        if url and job.new_url(url):
            print("hplayer: grab %s: switched to a fresh link from the player" % job.key)
            job.save(force=True)

    def _speed_loop(self):
        """Every SPEED_CHECK s, per series download: the real speed (all workers) over the last window.
        Slower than SLOW_BPS: switch to a fresh link from the player (try_faster). The window after a
        switch is an A/B test: if the fresh link did worse, switch back. One-off probes were useless
        here: the same link measured 0 and 0.8 MB/s a minute apart."""
        last = {}
        while True:
            time.sleep(SPEED_CHECK)
            now = time.time()
            for job in list(self.jobs.values()):
                if job.status != "downloading" or not job.source or not job.total:
                    last.pop(job.key, None)
                    continue
                have = job.have()
                prev = last.get(job.key)
                last[job.key] = (now, have)
                if not prev or have >= job.total:
                    continue
                bps = (have - prev[1]) / max(now - prev[0], 1)
                ab = getattr(job, "_ab", None)
                if ab:                                         # judging a switch made one window ago
                    job._ab = None
                    if bps * SWITCH_FACTOR < ab["bps"] and job.url == ab["new"]:
                        job.new_url(ab["old"])
                        job.save(force=True)
                        print("hplayer: grab %s: fresh link was slower (%.1f vs %.1f MB/s), back to the old one"
                              % (job.key, bps / 1e6, ab["bps"] / 1e6))
                    else:
                        print("hplayer: grab %s: fresh link: %.1f MB/s (was %.1f), keeping it"
                              % (job.key, bps / 1e6, ab["bps"] / 1e6))
                    continue
                if bps < SLOW_BPS and now - getattr(job, "_speed_try", 0) > LAG_RETRY:
                    job._speed_try = now
                    threading.Thread(target=self.try_faster, args=(job, bps), daemon=True).start()

    def try_faster(self, job, bps):
        """Switch a slow download to a fresh link from the player; _speed_loop judges it next window."""
        url = self.fresh_same_file(job)
        if not url:
            return
        old = job.url
        if job.new_url(url):
            job._ab = {"old": old, "new": url, "bps": bps}
            job.save(force=True)
            print("hplayer: grab %s: slow CDN node (%.1f MB/s): trying a fresh link from the player" % (job.key, bps / 1e6))

    def by_id(self, item_id):
        """The job behind a library id ("Show/Show.S01E02.mp4"), if any."""
        return next((j for j in self.jobs.values() if j.name.replace(os.sep, "/") == item_id), None)

    def reresolve(self, job):
        if time.time() - job._resolved_at < 60:
            return
        job._resolved_at = time.time()
        try:
            url, _ = self._fresh_url(job.source)
        except (OSError, ValueError) as e:
            job.note = "could not refresh the link (%s): open the series in the browser" % str(e)[:60]
            return
        size = remote_size(url, None)
        if job.total and size != job.total:
            job.note = "the player gave another encode (%s bytes); open the series in the browser" % size
            return
        job.url = url
        print("hplayer: grab %s: fresh link from the player" % job.key)
        job.start()

    def _pump_loop(self):
        while True:
            self.wake.wait(5)
            self.wake.clear()
            try:
                self._pump()
            except Exception as e:  # keep the queue alive whatever happens
                self.queue_note = str(e)
                print("hplayer: queue:", e)

    def _pump(self):
        if sum(1 for j in self.jobs.values() if j.status in ("queued", "downloading")) >= QUEUE_PARALLEL:
            return
        with self.lock:
            if not self.queue:
                self.queue_note = None
                return
            q = self.queue[0]
        try:
            url, got_q = self._fresh_url(q)
        except (OSError, ValueError) as e:
            self.queue_note = "waiting: could not get a link for S%02dE%02d (%s). Open the series in the browser." % (
                q["season"], q["episode"], str(e)[:60])
            time.sleep(30)
            return
        self.queue_note = None
        with self.lock:   # taken off the queue while the link was picked (another voice-over chosen, queue cleared)
            if not any(x is q for x in self.queue):
                return
        meta = {"series": q["series"], "season": q["season"], "episode": q["episode"],
                "title": q.get("title") or "Episode %d" % q["episode"], "description": q.get("description"), "voice": q.get("voice")}
        src = {k: q.get(k) for k in ("embed", "page", "data", "quality", "voice", "season", "episode", "cookie")}
        self.add(url, None, meta, poster=q.get("poster"), source=src)
        with self.lock:
            if self.queue and self.queue[0] is q:
                self.queue.pop(0)
            self._save_queue()
        self.wake.set()   # a free slot left? the next episode starts now, not in 5 s
        print("hplayer: queue: started %s S%02dE%02d (%dp), %d left" % (q["series"], q["season"], q["episode"], got_q, len(self.queue)))

    def queue_info(self):
        with self.lock:
            return {"note": self.queue_note, "page": self.queue[0].get("page") if self.queue else None,   # where to fix it
                    "items": [{"series": q["series"], "season": q["season"], "episode": q["episode"],
                               "voice": q.get("voice"), "quality": q["quality"]} for q in self.queue]}
