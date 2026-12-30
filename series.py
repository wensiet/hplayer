"""Series added from the Chrome extension: every episode shows up in the library, downloaded or not.

    state/series.json   [{id, name, embed, page, voice, quality, description, seasons: [...]}]

An episode that is not on disk yet is a "remote" library item whose id is exactly the path the
file will get ("Show/Show.S01E03.mp4"), so progress, ordering and the TV's "next episode" work the
same before and after the download. When the TV asks for it (/media/<id>), the server takes a fresh
link from the player (playlist.py), starts the download (grab.py) and answers as soon as the start
of the file is in. Ahead of that only the episode after the one being watched is queued, and
whatever the admin page asks for (prefetch); the queue downloads them one at a time.
"""

import datetime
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
    """Into the credits: where they were found (endcredits.py), else the last min(90 s, 10%).
    Same rule as the TV page and admin."""
    d = p.get("duration") or 0
    return bool(d) and (p.get("position") or 0) >= (p.get("credits") or d - min(90, 0.1 * d))


REFETCH_EVERY = 6 * 3600   # playlists of series are re-read this often (new episodes, voices catching up)
NEW_DAYS = 30              # an episode found by re-reading is news for this long, unless it is started before
LATE_DAYS = 60             # aired longer ago and still not on the site: it will not come, or is numbered differently


def keep_lost_voices(old, new):
    """The seasons just read, plus every voice-over that was there before and is in no episode now.
    A site may list each voice with a request of its own, and one that failed looks like a voice that is
    gone (seen live: the chosen one vanished for a few hours, and the next episode came in another)."""
    have = {v["title"] for s in new for e in s["episodes"] for v in e["voices"]}
    lost = set()
    for s in old or []:
        for e in s["episodes"]:
            for v in e["voices"]:
                if v["title"] in have:
                    continue
                lost.add(v["title"])
                ns = next((x for x in new if x["season"] == s["season"]), None)
                if ns is None:
                    ns = dict(s, episodes=[])
                    new.append(ns)
                    new.sort(key=lambda x: x["season"])
                ne = next((x for x in ns["episodes"] if x["episode"] == e["episode"]), None)
                if ne is None:
                    ne = dict(e, voices=[])
                    ns["episodes"].append(ne)
                    ns["episodes"].sort(key=lambda x: x["episode"])
                ne["voices"].append(v)
    if lost:
        print("hplayer: voice-overs missing from the fresh playlist, kept: %s" % ", ".join(sorted(lost)))
    return new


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
        # the name comes from the request, and switching to a voice nobody has would drop every episode
        if voice and not any(v["title"] == voice for se in pl["seasons"] for e in se["episodes"] for v in e["voices"]):
            raise ValueError("the site has no such voice-over for this series")
        name = grab.series_folder(name)
        with self.lock:
            sub = next((s for s in self.subs if s["name"] == name), None)
            if not sub:
                sub = {"id": "%x" % int(time.time() * 1000), "name": name, "created": time.time()}
                self.subs.append(sub)
            before = sub.get("voice")
            voice = voice or before or ""   # none named: keep the one it has, that is not a switch
            same = sub.get("embed") and (sub["embed"] == embed or (
                playlist.video_prefix(embed) and playlist.video_prefix(embed) == playlist.video_prefix(sub["embed"])))
            sub.update({"embed": embed, "page": page, "voice": voice, "quality": int(quality),
                        "description": description or sub.get("description"),
                        "seasons": keep_lost_voices(sub.get("seasons"), pl["seasons"]) if same else pl["seasons"], "fetched": time.time(), "cookie": cookie or sub.get("cookie")})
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
        if before and before != voice:   # added again in another voice-over: that is a switch, not a second series
            self._replace_files(sub, before)
        return sub

    # -- voice-overs
    def by_name(self, name):
        return next((s for s in self.subs if s["name"] == name), None)

    def voices(self, sub):
        """[{title, episodes, current}], the one out in most episodes first."""
        count = {}
        for se in sub["seasons"]:
            for e in se["episodes"]:
                for t in {v["title"] for v in e["voices"]}:
                    count[t] = count.get(t, 0) + 1
        return [{"title": t, "episodes": count[t], "current": t == sub.get("voice")}
                for t in sorted(count, key=lambda t: (-count[t], t))]

    def set_voice(self, sub, voice, item_id=None):
        """Switch the series to another voice-over. Its link is tried first (for item_id, what the viewer is
        on), so a voice that gives no video changes nothing. Then the episodes downloaded in other voices are
        removed: they come back in the new one when played, at the same place (the id is the same)."""
        if not any(v["title"] == voice for v in self.voices(sub)):
            raise ValueError("this series has no such voice-over")
        trial = dict(sub, voice=voice)
        eps = self._episodes(trial)
        pick = next((x for x in eps if self._ep_id(sub, x[0], x[1]) == item_id), None) if item_id else eps[0]
        if not pick:
            raise ValueError("this episode is not out in this voice-over")
        try:
            self.grabs._fresh_url(self._source(trial, pick[0], pick[1], pick[3]))
        except (OSError, ValueError) as e:
            raise ValueError("the site gives no video in this voice-over (%s)" % str(e)[:80])
        before = sub.get("voice")
        with self.lock:
            sub["voice"] = voice
            self._save()
        self.note.pop(sub["id"], None)
        self._replace_files(sub, before)
        print("hplayer: series %s: voice-over %s (was %s)" % (sub["name"], voice, before))

    def _replace_files(self, sub, before):
        """After a switch: drop what is downloaded, downloading or queued in another voice, for the episodes
        the new voice has. An episode it does not have stays as it is, labelled with its own voice."""
        voice, prefix = sub.get("voice"), grab.series_folder(sub["name"]) + "/"
        if not voice:
            return
        self._prefetched = {i for i in self._prefetched if not i.startswith(prefix)}
        with self.grabs.lock:
            ours = [q for q in self.grabs.queue if grab.series_folder(q["series"]) + "/" == prefix]
            self.grabs.queue = [q for q in self.grabs.queue if not any(q is x for x in ours)]
            self.grabs._save_queue()
        has = {self._ep_id(sub, s, e) for s, e, _t, v in self._episodes(sub) if v["data"] is not None}
        for se in sub["seasons"]:
            for e in se["episodes"]:
                rel = grab.series_rel(sub["name"], se["season"], e["episode"])
                iid, path = rel.replace(os.sep, "/"), os.path.join(self.inputs, rel)
                with self._starting.setdefault(rel, threading.Lock()):
                    job = next((j for j in list(self.grabs.jobs.values()) if j.name == rel), None)
                    there = os.path.lexists(path)
                    if not job and not there:
                        continue
                    side = grab.read_sidecar(path) if there else {}
                    now = side.get("voice") or (job.meta.get("voice") if job else None) or before
                    if now == voice:
                        continue
                    if iid not in has:
                        if there and now and not side.get("voice"):   # from before the voice was written down
                            grab.write_sidecar(path, dict(side, voice=now))
                        continue
                    if job:
                        self.grabs.cancel(job.key, delete=job.status != "done")
                    grab.remove_downloaded_subs(path)     # timed for the old file
                    for f in (path, os.path.splitext(path)[0] + ".json"):
                        if os.path.lexists(f):
                            os.remove(f)
        self.prefetch([self._ep_id(sub, q["season"], q["episode"]) for q in ours])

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
        now = time.time()
        with self.lock:
            last = self._last(sub)
            sub["seasons"], sub["fetched"] = keep_lost_voices(sub["seasons"], pl["seasons"]), now
            # new = after the last one we had: a voice-over catching up on an old episode is not news
            added = [self._ep_id(sub, s, e) for s, e, _t, v in self._episodes(sub)
                     if last and (s, e) > last and v["data"] is not None]
            sub["new"] = {i: at for i, at in (sub.get("new") or {}).items() if now - at < NEW_DAYS * 86400}
            sub["new"].update({i: now for i in added})
            self._save()
        self.note.pop(sub["id"], None)
        if added:
            print("hplayer: series %s: %d new episode(s) in its voice" % (sub["name"], len(added)))

    def refetch_stale(self, max_age=REFETCH_EVERY):
        """Re-read the playlists not read for max_age: new episodes, and episodes now out in the
        chosen voice, show up without opening the site again."""
        for sub in list(self.subs):
            if time.time() - (sub.get("fetched") or 0) > max_age:
                self._refetch(sub)

    # -- new episodes
    def _last(self, sub):
        """(season, episode) of the last episode out in the chosen voice, None if there is none."""
        return max(((s, e) for s, e, _t, v in self._episodes(sub) if v["data"] is not None), default=None)

    def new_ids(self, progress):
        """{id: when it was found} of the new episodes not started yet, of series the viewer has begun."""
        now, out = time.time(), {}
        for sub in list(self.subs):
            prefix = grab.series_folder(sub["name"]) + "/"
            if sub.get("new") and any(i.startswith(prefix) for i in progress):
                out.update({i: at for i, at in dict(sub["new"]).items() if now - at < NEW_DAYS * 86400})
        return out

    def drop_new(self, item_id):
        """The viewer is watching it, or deleted it: not news any more, and not to be downloaded ahead again."""
        for sub in list(self.subs):
            if item_id in (sub.get("new") or {}):
                with self.lock:
                    sub["new"].pop(item_id, None)
                    self._save()

    def prefetch_new(self, progress):
        """Caught up with a series: its new episode downloads ahead (one, like while watching)."""
        for sub in list(self.subs):
            new = sub.get("new") or {}
            ids = [self._ep_id(sub, s, e) for s, e, _t, _v in self._episodes(sub)] if new else []
            for before, iid in zip(ids, ids[1:]):
                if iid in new and iid not in progress and is_watched(progress.get(before) or {}):
                    self.prefetch_next(before)

    def update_next(self, lookup, max_age=86400):
        """Ask when the episode after the last one airs. lookup(title, (season, episode)) -> {season, episode,
        date, ended} or None (recs.Recs.next_air)."""
        for sub in list(self.subs):
            last, old = self._last(sub), sub.get("next") or {}
            if not last or (old.get("after") == list(last) and time.time() - old.get("at", 0) < max_age):
                continue
            try:
                got = lookup(sub["name"], last)
            except (OSError, ValueError) as e:
                print("hplayer: series %s: no air date: %s" % (sub["name"], e))
                continue
            with self.lock:
                sub["next"] = dict(got or {}, after=list(last), at=time.time())
                self._save()

    def shows(self, today=None):
        """{series: {next: {season, episode, date, aired} or None, ended, note}} for the TV: what to wait
        for, and why nothing new may come."""
        today, out = today or datetime.date.today(), {}
        for sub in list(self.subs):
            n, last = sub.get("next") or {}, self._last(sub)
            nxt = None
            if n.get("date") and last and n.get("after") == list(last):
                try:
                    late = (today - datetime.date.fromisoformat(n["date"])).days
                except ValueError:
                    late = LATE_DAYS + 1
                if late <= LATE_DAYS:
                    nxt = {"season": n["season"], "episode": n["episode"], "date": n["date"], "aired": late > 0}
            out[sub["name"]] = {"next": nxt, "ended": bool(n.get("ended")), "note": self.note.get(sub["id"])}
        return out

    def info(self):
        out = []
        for s in self.subs:
            eps = [(se, ep) for se, ep, _t, _v in self._episodes(s)]   # in its voice only
            have = sum(1 for k in eps if os.path.lexists(os.path.join(self.inputs, grab.series_rel(s["name"], *k))))
            out.append({"id": s["id"], "name": s["name"], "voice": s.get("voice"), "voices": self.voices(s), "quality": s.get("quality"),
                        "page": s.get("page"),
                        "episodes": len(eps), "downloaded": have, "note": self.note.get(s["id"])})
        return out

    # -- episodes
    def _episodes(self, sub):
        """[(season, episode, title, voice data)] in watch order, in the chosen voice only: an episode
        not out in that voice yet is left out until it is (the playlist is re-read, refetch_stale),
        instead of coming in another voice. If the chosen voice is in no episode at all (renamed on the
        site), all are listed but with no data: playing one says so (ensure), never another voice.
        Without a chosen voice each episode has its first one."""
        want = sub.get("voice")
        gone = bool(want) and not any(v["title"] == want for se in sub["seasons"] for e in se["episodes"] for v in e["voices"])
        out = []
        for se in sub["seasons"]:
            for e in se["episodes"]:
                v = next((v for v in e["voices"] if not want or v["title"] == want), None)
                if gone:
                    v = {"title": want, "data": None}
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

    def comes_back(self, item_id):
        """Does playing this episode download it again once its file is gone?"""
        hit = self.find(item_id)
        return bool(hit) and self._episodes(hit[0])[hit[1]][3]["data"] is not None

    def remote_items(self, present_ids):
        """Library entries for episodes that are not on disk (or downloading) yet."""
        items = []
        queued = self.queued_ids()
        for sub in self.subs:
            folder = os.path.join(self.inputs, sub["name"])
            poster = next(("/file/" + "/".join((sub["name"], "folder" + x)) for x in (".jpg", ".png", ".webp")
                           if os.path.exists(os.path.join(folder, "folder" + x))), None)
            note = self.note.get(sub["id"])
            for s, e, title, v in self._episodes(sub):
                iid = self._ep_id(sub, s, e)
                if iid in present_ids:
                    continue
                items.append({
                    "id": iid, "title": title, "series": sub["name"], "season": s, "episode": e, "voice": v["title"],
                    "year": None, "description": sub.get("description") or "", "size": 0, "added": sub.get("created", 0),
                    "has_meta": False, "url": "/media/" + "/".join(map(_q, iid.split("/"))), "poster": poster,
                    "subs": [], "faststart": True, "audio_tracks": None, "audio": None, "meta_error": None,
                    "download": {"remote": True, "streamable": True, "have": 0, "total": None,
                                 "status": "queued" if iid in queued else "remote", "note": note, "page": sub.get("page")},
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
            hit = self.find(item_id)   # the voice-over may have been switched while we waited
            if not hit:
                return None
            v = self._episodes(sub)[hit[1]][3]
            if v["data"] is None:
                self.note[sub["id"]] = "the site has no “%s” any more: choose another voice-over" % v["title"]
                raise ValueError(self.note[sub["id"]])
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
            if v["data"] is None:
                continue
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
        sub, i = hit
        eps = self._episodes(sub)
        if i + 1 < len(eps):   # nothing after it yet: ask again, it may come out while this one plays
            self._prefetched.add(item_id)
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
            # every episode, not only those out in the chosen voice: one kept in another voice is ours too
            for s, e in [(se["season"], x["episode"]) for se in sub["seasons"] for x in se["episodes"]]:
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
                grab.remove_downloaded_subs(path)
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
