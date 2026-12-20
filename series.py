"""Series added from the Chrome extension: every episode shows up in the library, downloaded or not.

    state/series.json   [{id, name, embed, page, voice, quality, description, seasons: [...]}]

An episode that is not on disk yet is a "remote" library item whose id is exactly the path the
file will get ("Show/Show.S01E03.mp4"), so progress, ordering and the TV's "next episode" work the
same before and after the download. When the TV asks for it (/media/<id>), the server takes a fresh
link from the player (playlist.py), starts the download (grab.py) and answers as soon as the start
of the file is in. Ahead of that only the episode after the one being watched is queued, and
whatever the admin page asks for (prefetch); the queue downloads them one at a time.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time

import grab
import playlist

# retention: only episodes of series added from the extension are removed, they come back on demand
KEEP_WATCHED_DAYS = float(os.environ.get("HPLAYER_KEEP_WATCHED_DAYS", "2"))   # watched -> deleted after this
KEEP_IDLE_DAYS = float(os.environ.get("HPLAYER_KEEP_IDLE_DAYS", "30"))        # untouched -> deleted after this
MIN_FREE_GB = float(os.environ.get("HPLAYER_MIN_FREE_GB", "20"))              # below this: watched go first, now
BROWSER = os.environ.get("HPLAYER_BROWSER", "Google Chrome")   # the macOS app that has the extension (`open -a`)


def is_watched(p):
    """Into the credits: the last min(90 s, 10%). Same rule as the TV page and admin."""
    d = p.get("duration") or 0
    return bool(d) and (p.get("position") or 0) >= d - min(90, 0.1 * d)


REFETCH_EVERY = 6 * 3600   # playlists of series are re-read this often (new episodes, voices catching up)

class Series:
    def __init__(self, path, inputs, grabs):
        self.path = path
        self.inputs = inputs
        self.grabs = grabs
        self.lock = threading.Lock()
        self.subs = []
        self.note = {}            # series id -> problem to show (expired player page, ...)
        self.refreshed = threading.Condition()   # notified when the extension sends a fresh player link
        self._opened = {}         # page -> time we last opened it in Chrome
        self._starting = {}       # episode path -> lock: one download per episode, however many requests
        self._prefetched = set()  # episodes whose next one was queued already: a cancelled download stays cancelled
        grabs.on_stale = self.reopen

    # -- storage
    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                self.subs = json.load(f)
        except (OSError, ValueError):
            self.subs = []

    def _save(self):
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.subs, f, ensure_ascii=False)
        os.replace(self.path + ".tmp", self.path)

    # -- managing
    def add(self, embed, page, name, voice, quality, poster=None, description=None, cookie=None):
        pl = playlist.fetch(embed, page, cookie)
        if pl["kind"] != "series":
            raise ValueError("this is a film, not a series")
        name = grab.series_folder(name)
        with self.lock:
            sub = next((s for s in self.subs if s["name"] == name), None)
            if not sub:
                sub = {"id": "%x" % int(time.time() * 1000), "name": name, "created": time.time()}
                self.subs.append(sub)
            sub.update({"embed": embed, "page": page, "voice": voice, "quality": int(quality),
                        "description": description or sub.get("description"),
                        "seasons": pl["seasons"], "fetched": time.time(), "cookie": cookie or sub.get("cookie")})
            self._save()
        folder = os.path.join(self.inputs, name)
        os.makedirs(folder, exist_ok=True)
        if poster:
            data, ext = poster
            for old in (".jpg", ".png", ".webp"):
                if os.path.exists(os.path.join(folder, "folder" + old)):
                    os.remove(os.path.join(folder, "folder" + old))
            with open(os.path.join(folder, "folder" + ext), "wb") as f:
                f.write(data)
        self.note.pop(sub["id"], None)
        return sub

    def remove(self, sid):
        """Forget a series. Returns its folder name (None if unknown); files are the caller's business."""
        with self.lock:
            sub = next((s for s in self.subs if s["id"] == sid), None)
            self.subs = [s for s in self.subs if s["id"] != sid]
            self._save()
        return grab.series_folder(sub["name"]) if sub else None

    def refresh_embed(self, embed, page=None):
        """The player page was opened again: keep its newer link and re-read the playlist (new episodes)."""
        vid = playlist.video_prefix(embed)
        if not vid:
            return 0
        hits = [s for s in self.subs if s["embed"].startswith(vid)]
        for s in hits:
            s["embed"], s["page"] = embed, page or s.get("page")
            self.note.pop(s["id"], None)
            threading.Thread(target=self._refetch, args=(s,), daemon=True).start()
        with self.refreshed:
            self.refreshed.notify_all()
        return len(hits)

    def reopen(self, src, wait=40):
        """The player page behind 'src' expired: open the site page in the browser in the background; the
        extension picks up the new player link (/api/queue/refresh) and closes that tab again.
        Returns True if a fresh link arrived."""
        page = src.get("page")
        if not playlist.video_prefix(src.get("embed")):   # a site page player: its link does not expire
            return False
        if not page or not page.startswith(("http://", "https://")) or time.time() - self._opened.get(page, 0) < 300:
            return False
        self._opened[page] = time.time()
        old = src.get("embed")
        print("hplayer: player link expired, opening %s in %s to refresh it" % (page, BROWSER))
        try:
            subprocess.Popen(["open", "-g", "-a", BROWSER, page.split("#")[0] + "#hplayer-refresh"])
        except OSError:
            return False
        vid = playlist.video_prefix(old)
        deadline = time.time() + wait
        with self.refreshed:
            while time.time() < deadline:
                if src.get("embed") != old:
                    return True
                fresh = next((x["embed"] for x in self.subs if vid and x["embed"].startswith(vid) and x["embed"] != old), None)
                if fresh:
                    src["embed"] = fresh
                    return True
                self.refreshed.wait(deadline - time.time())
        return False

    def _refetch(self, sub):
        try:
            pl = playlist.fetch(sub["embed"], sub.get("page"), sub.get("cookie"))
        except (OSError, ValueError) as e:
            self.note[sub["id"]] = "the playlist cannot be read (%s)" % str(e)[:60]
            return
        before = len(self._episodes(sub))
        with self.lock:
            sub["seasons"], sub["fetched"] = pl["seasons"], time.time()
            self._save()
        self.note.pop(sub["id"], None)
        added = len(self._episodes(sub)) - before
        if added > 0:
            print("hplayer: series %s: %d new episode(s) in its voice" % (sub["name"], added))

    def refetch_stale(self, max_age=REFETCH_EVERY):
        """Re-read the playlists not read for max_age: new episodes, and episodes now out in the
        chosen voice, show up without opening the site again."""
        for sub in list(self.subs):
            if time.time() - (sub.get("fetched") or 0) > max_age:
                self._refetch(sub)

    def info(self):
        out = []
        for s in self.subs:
            eps = [(se, ep) for se, ep, _t, _v in self._episodes(s)]   # in its voice only
            have = sum(1 for k in eps if os.path.lexists(os.path.join(self.inputs, grab.series_rel(s["name"], *k))))
            out.append({"id": s["id"], "name": s["name"], "voice": s.get("voice"), "quality": s.get("quality"),
                        "page": s.get("page"),
                        "episodes": len(eps), "downloaded": have, "note": self.note.get(s["id"])})
        return out

    # -- episodes
    def _episodes(self, sub):
        """[(season, episode, title, voice data)] in watch order, in the chosen voice only: an episode
        not out in that voice yet is left out until it is (the playlist is re-read, refetch_stale),
        instead of coming in another voice. Only if the chosen voice is in no episode at all (renamed
        on the site, or none chosen) does each episode fall back to its first voice."""
        want = sub.get("voice")
        strict = bool(want) and any(v["title"] == want for se in sub["seasons"] for e in se["episodes"] for v in e["voices"])
        out = []
        for se in sub["seasons"]:
            for e in se["episodes"]:
                v = next((v for v in e["voices"] if v["title"] == want), None)
                if v is None and not strict:
                    v = (e["voices"] or [None])[0]
                if v:
                    out.append((se["season"], e["episode"], e.get("title") or "Episode %d" % e["episode"], v))
        return out

    def _ep_id(self, sub, s, e):
        return grab.series_rel(sub["name"], s, e).replace(os.sep, "/")

    def find(self, item_id):
        """(sub, index into _episodes) for a library id of one of our episodes, else None."""
        for sub in self.subs:
            prefix = grab.series_folder(sub["name"]) + "/"
            if not item_id.startswith(prefix):
                continue
            eps = self._episodes(sub)
            for i, (s, e, _t, _v) in enumerate(eps):
                if self._ep_id(sub, s, e) == item_id:
                    return sub, i
        return None

    def remote_items(self, present_ids):
        """Library entries for episodes that are not on disk (or downloading) yet."""
        items = []
        queued = self.queued_ids()
        for sub in self.subs:
            folder = os.path.join(self.inputs, sub["name"])
            poster = next(("/file/" + "/".join((sub["name"], "folder" + x)) for x in (".jpg", ".png", ".webp")
                           if os.path.exists(os.path.join(folder, "folder" + x))), None)
            note = self.note.get(sub["id"])
            for s, e, title, _v in self._episodes(sub):
                iid = self._ep_id(sub, s, e)
                if iid in present_ids:
                    continue
                items.append({
                    "id": iid, "title": title, "series": sub["name"], "season": s, "episode": e,
                    "year": None, "description": sub.get("description") or "", "size": 0, "added": sub.get("created", 0),
                    "has_meta": False, "url": "/media/" + "/".join(map(_q, iid.split("/"))), "poster": poster,
                    "subtitles": None, "faststart": True, "audio_tracks": None, "audio": None, "meta_error": None,
                    "download": {"remote": True, "streamable": True, "have": 0, "total": None,
                                 "status": "queued" if iid in queued else "remote", "note": note},
                })
        return items

    def _source(self, sub, s, e, v):
        return {"embed": sub["embed"], "page": sub.get("page"), "data": v["data"], "quality": sub.get("quality", 1080),
                "voice": v["title"], "season": s, "episode": e, "cookie": sub.get("cookie")}

    def ensure(self, item_id, timeout=60):
        """The TV wants this episode: download it now (if needed) and wait until
        the file is playable. Returns the path, or raises ValueError with a reason."""
        hit = self.find(item_id)
        if not hit:
            return None
        sub, i = hit
        eps = self._episodes(sub)
        s, e, title, v = eps[i]
        dest = os.path.join(self.inputs, grab.series_rel(sub["name"], s, e))
        if os.path.lexists(dest):
            return dest
        rel = grab.series_rel(sub["name"], s, e)
        # The TV asks again while a slow CDN is still picking a link: the second request must wait
        # for the first one's download, not start another copy ("S01E05 [2]").
        with self._starting.setdefault(rel, threading.Lock()):
            job = next((j for j in self.grabs.jobs.values()
                        if j.name == rel and j.status not in ("cancelled", "done")), None)
            if not job:
                src = self._source(sub, s, e, v)
                try:
                    url, _q = self.grabs._fresh_url(src)
                except (OSError, ValueError) as err:
                    self.note[sub["id"]] = "the player link expired: open the series page in the browser"
                    raise ValueError("could not get a link (%s). Open the series page in the browser." % str(err)[:80])
                meta = {"series": sub["name"], "season": s, "episode": e, "title": title, "description": sub.get("description"),
                        "voice": v["title"]}   # the server picks the matching audio track by it (original_track)
                with self.grabs.lock:   # it was queued: it starts right now instead
                    self.grabs.queue = [q for q in self.grabs.queue
                                        if not (q["series"] == sub["name"] and q["season"] == s and q["episode"] == e)]
                job, _ = self.grabs.add(url, None, meta, source=src)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if os.path.lexists(dest):
                return dest
            if job.status in ("error", "cancelled"):
                raise ValueError(job.error or "download cancelled")
            time.sleep(0.3)
        raise ValueError("the CDN is slow to give the start of the episode, try again in a minute")


    def prefetch(self, ids):
        """Queue these episodes for download: one at a time, after the series downloads running now.
        Returns how many were queued (on disk, downloading or queued already: skipped)."""
        n = 0
        for iid in ids:
            hit = self.find(iid)
            if not hit:
                continue
            sub, i = hit
            s, e, title, v = self._episodes(sub)[i]
            n += self.grabs.enqueue(sub["embed"], sub.get("page"), sub["name"], sub.get("quality", 1080),
                                    [{"season": s, "episode": e, "title": title, "voice": v["title"], "data": v["data"]}],
                                    description=sub.get("description"), cookie=sub.get("cookie"))
        return n

    def prefetch_next(self, item_id):
        """The TV is playing this episode: get the next one ready, so it starts without waiting for the CDN."""
        if item_id in self._prefetched:
            return
        hit = self.find(item_id)
        if not hit:
            return
        self._prefetched.add(item_id)
        sub, i = hit
        eps = self._episodes(sub)
        if i + 1 < len(eps):
            s, e, _t, _v = eps[i + 1]
            self.prefetch([self._ep_id(sub, s, e)])

    def queued_ids(self):
        with self.grabs.lock:
            return {grab.series_rel(q["series"], q["season"], q["episode"]).replace(os.sep, "/") for q in self.grabs.queue}

    # -- retention
    def _local_episodes(self):
        """[(path, item id, size, mtime)] of finished downloads of our series (not in-progress ones)."""
        out = []
        for sub in self.subs:
            for s, e, _t, _v in self._episodes(sub):
                rel = grab.series_rel(sub["name"], s, e)
                path = os.path.join(self.inputs, rel)
                if os.path.isfile(path) and not os.path.islink(path):
                    st = os.stat(path)
                    out.append((path, rel.replace(os.sep, "/"), st.st_size, st.st_mtime))
        return out

    def cleanup(self, progress, protect=(), dry_run=False):
        """Delete episodes per the retention rules. progress: {id: {position, duration, updated}}.
        protect: ids never to delete now (playing, next). Returns [(id, size, reason)]."""
        now = time.time()
        gone, candidates = [], []
        for path, iid, size, mtime in self._local_episodes():
            if iid in protect:
                continue
            p = progress.get(iid) or {}
            watched = is_watched(p)
            touched = max(p.get("updated") or 0, mtime)
            if watched and now - (p.get("updated") or 0) > KEEP_WATCHED_DAYS * 86400:
                gone.append((path, iid, size, "watched more than %g days ago" % KEEP_WATCHED_DAYS))
            elif now - touched > KEEP_IDLE_DAYS * 86400:
                gone.append((path, iid, size, "untouched for %g days" % KEEP_IDLE_DAYS))
            elif watched:
                candidates.append((p.get("updated") or 0, path, iid, size))
        free = shutil.disk_usage(self.inputs).free - sum(g[2] for g in gone)
        for _t, path, iid, size in sorted(candidates):       # low on disk: oldest watched first
            if free >= MIN_FREE_GB * 1024 ** 3:
                break
            gone.append((path, iid, size, "low disk space"))
            free += size
        if not dry_run:
            for path, iid, size, why in gone:
                base = os.path.splitext(path)[0]
                for f in (path, base + ".json"):
                    try:
                        os.remove(f)
                    except OSError:
                        pass
                print("hplayer: retention: removed %s (%d MB, %s)" % (iid, size >> 20, why))
        return [(iid, size, why) for _p, iid, size, why in gone]

    def storage(self, progress, protect=()):
        local = self._local_episodes()
        du = shutil.disk_usage(self.inputs)
        would = self.cleanup(progress, protect, dry_run=True)
        watched = [x for x in local if is_watched(progress.get(x[1]) or {})]
        return {"free": du.free, "total": du.total, "series_bytes": sum(x[2] for x in local),
                "series_files": len(local), "watched_bytes": sum(x[2] for x in watched),
                "pending_bytes": sum(w[1] for w in would),
                "policy": {"keep_watched_days": KEEP_WATCHED_DAYS, "keep_idle_days": KEEP_IDLE_DAYS, "min_free_gb": MIN_FREE_GB}}


def _q(part):
    from urllib.parse import quote
    return quote(part)
