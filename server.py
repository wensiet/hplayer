#!/usr/bin/env python3
"""hplayer — tiny home media server for a TV browser.

Serves MP4 files from ./inputs over plain HTTP with Range support, so the TV
downloads ahead and buffers (unlike AirPlay mirroring, which is real-time).

Layout:
    inputs/Show.S01E02.mp4     the video
    inputs/Show.S01E02.json    optional metadata (title, series, season, episode, ...)
    inputs/Show.S01E02.jpg     optional poster (.jpg / .jpeg / .png / .webp)
    inputs/Show.S01E02.srt     optional subtitles (.srt or .vtt); Show.S01E02.English.srt: one of several

Subfolders are fine. Only the Python standard library is used.
"""

import json
import mimetypes
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import base64
import ipaddress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import endcredits
import grab
import playlist
import recs
import series

ROOT = os.path.dirname(os.path.abspath(__file__))
INPUTS = os.path.abspath(os.environ.get("HPLAYER_INPUTS", os.path.join(ROOT, "inputs")))
STATE_DIR = os.path.join(ROOT, "state")
PROGRESS_FILE = os.path.abspath(os.environ.get("HPLAYER_PROGRESS", os.path.join(STATE_DIR, "progress.json")))
WEB_DIR = os.path.join(ROOT, "web")
PORT = int(os.environ.get("HPLAYER_PORT", "8080"))
EXTRA_HOSTS = {h.strip().lower() for h in os.environ.get("HPLAYER_HOSTS", "").split(",") if h.strip()}
DOWNLOADS = os.path.abspath(os.path.expanduser(os.environ.get("HPLAYER_DOWNLOADS", "~/Downloads")))
GRAB_DIR = os.path.abspath(os.environ.get("HPLAYER_GRABS", os.path.join(STATE_DIR, "grabs")))   # downloads started by the Chrome extension (grab.py)

VIDEO_EXT = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}
POSTER_EXT = (".jpg", ".jpeg", ".png", ".webp")
SUB_EXT = grab.SUB_EXT
CHUNK = 1024 * 1024
PARTIAL_EXT = (".crdownload", ".part")   # Chrome, Firefox; Safari uses a "<name>.download/" folder
GROW_TIMEOUT = 120                       # stop waiting for a growing download after this many idle seconds

EP_RE = re.compile(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,3})")
EP_RE_X = re.compile(r"(?<!\d)(\d{1,2})x(\d{2,3})(?!\d)")


# --------------------------------------------------------------------------- library

def mp4_info(path):
    """Look at top-level MP4 boxes.
    faststart: True if 'moov' precedes 'mdat' (instant start, and a partial download is playable),
               False if moov is at the end, None if unknown.
    total:     final file size implied by the mdat header when moov comes first (lets us stream a
               file that is still downloading), else None."""
    info = {"faststart": None, "total": None}
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            pos, seen_moov = 0, False
            while pos + 8 <= size:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                box_size, box_type = struct.unpack(">I4s", hdr)
                if box_size == 1:
                    box_size = struct.unpack(">Q", f.read(8))[0]
                elif box_size == 0:
                    box_size = None
                if box_type == b"moov":
                    seen_moov = True
                    info["faststart"] = True
                if box_type == b"mdat":
                    if not seen_moov:
                        info["faststart"] = False
                    elif box_size:
                        info["total"] = pos + box_size
                    break
                if not box_size or box_size < 8:
                    break
                pos += box_size
    except OSError:
        pass
    return info


_tracks_cache: dict = {}


def mp4_tracks(path):
    """List tracks in the moov box: type, codec, language, enabled flag, and byte offsets we can patch.
    Works on partial downloads as long as moov is at the start."""
    st = os.stat(path)
    with open(path, "rb") as f:
        size = st.st_size
        pos, moov = 0, None
        while pos + 8 <= size:
            f.seek(pos)
            n, t = struct.unpack(">I4s", f.read(8))
            hdr = 8
            if n == 1:
                n = struct.unpack(">Q", f.read(8))[0]
                hdr = 16
            if t == b"moov":
                moov = (pos, hdr, n)
                break
            if t == b"mdat" or n < 8:
                return []
            pos += n
        if not moov or moov[0] + moov[2] > size:
            return []
        key = (path, st.st_ino, moov)
        if key in _tracks_cache:
            return _tracks_cache[key]
        f.seek(moov[0])
        buf = f.read(moov[2])

    tracks = []

    def boxes(start, end):
        p = start
        while p + 8 <= end:
            n, t = struct.unpack(">I4s", buf[p:p + 8])
            h = 8
            if n == 1:
                n = struct.unpack(">Q", buf[p + 8:p + 16])[0]
                h = 16
            if n < 8 or p + n > end:
                return
            yield p, h, n, t
            p += n

    def walk(start, end, tr):
        for p, h, n, t in boxes(start, end):
            if t in (b"mdia", b"minf", b"stbl"):
                walk(p + h, p + n, tr)
            elif t == b"tkhd":
                tr["flags_off"] = moov[0] + p + h + 1   # 24-bit flags after the version byte
                tr["enabled"] = bool(buf[p + h + 3] & 1)
            elif t == b"hdlr":
                tr["type"] = buf[p + h + 8:p + h + 12].decode("latin-1")
            elif t == b"mdhd":
                ver = buf[p + h]
                o = p + h + (20 if ver == 0 else 32)
                code = struct.unpack(">H", buf[o:o + 2])[0]
                tr["lang"] = "".join(chr(((code >> sh) & 31) + 0x60) for sh in (10, 5, 0))
            elif t == b"stsd":
                tr["codec"] = buf[p + h + 12:p + h + 16].decode("latin-1")
            elif t == b"udta":
                for q, qh, qn, qt in boxes(p + h, p + n):
                    if qt == b"name":
                        tr["name"] = buf[q + qh:q + qn].rstrip(b"\x00").decode("utf-8", "replace").strip()

    for p, h, n, t in boxes(moov[1], moov[2]):
        if t == b"trak":
            tr = {"index": len(tracks), "moov_off": moov[0], "moov_len": moov[2]}
            walk(p + h, p + n, tr)
            tracks.append(tr)
    _tracks_cache[key] = tracks
    return tracks


_layout_cache: dict = {}
MAX_MOOV_FOR_TV = 8 * 1024 * 1024  # LG's demuxer gave up when mdat started ~65 MB in; 9 MB was fine


def build_layout(path, audio=None):
    """TV demuxers give up when the media data ('mdat') starts far into the file, which happens when
    moov is huge (e.g. 11 audio tracks -> 65 MB). Build a *virtual* file: the original bytes up to
    moov, then a compact moov holding only the first video track and one audio track (chunk offsets
    shifted), then the rest of the original file. Nothing on disk changes.
    Returns {"head": bytes, "resume": offset in the real file where the virtual tail continues,
    "shift": bytes removed} or None when the file is fine as it is."""
    tracks = mp4_tracks(path)
    if not tracks:
        return None
    auds = [t for t in tracks if t.get("type") == "soun"]
    video = next((t for t in tracks if t.get("type") == "vide"), None)
    if audio is None or not 0 <= audio < len(auds):
        keep_audio = ([t for t in auds if t.get("enabled")] or auds or [None])[0]
    else:
        keep_audio = auds[audio]
    keep = {t["index"] for t in (video, keep_audio) if t}
    explicit = audio is not None and keep_audio is not None and not keep_audio.get("enabled")
    moov_off, moov_len = tracks[0]["moov_off"], tracks[0]["moov_len"]
    if len(keep) == len(tracks) and not explicit:
        return None
    key = (path, os.stat(path).st_ino, tuple(sorted(keep)))
    if key in _layout_cache:
        return _layout_cache[key]

    with open(path, "rb") as f:
        f.seek(0)
        prefix = f.read(moov_off)
        buf = bytearray(f.read(moov_len))
    hdr = 16 if struct.unpack(">I", buf[:4])[0] == 1 else 8

    def children(b, start, end):
        p = start
        while p + 8 <= end:
            n = struct.unpack(">I", b[p:p + 4])[0]
            h = 8
            if n == 1:
                n = struct.unpack(">Q", b[p + 8:p + 16])[0]
                h = 16
            if n < 8 or p + n > end:
                return
            yield p, h, n, bytes(b[p + 4:p + 8])
            p += n

    # first pass: keep wanted traks, neutralise dangling track references, enable chosen audio
    kept, idx = [], 0
    for p, h, n, t in children(buf, hdr, moov_len):
        box = bytearray(buf[p:p + n])
        if t == b"trak":
            if idx in keep:
                tr = tracks[idx]
                if tr.get("type") == "soun":
                    o = tr["flags_off"] - moov_off - p
                    box[o:o + 3] = b"\x00\x00\x03"  # enabled + in_movie
                for q, qh, qn, qt in children(box, h, n):
                    if qt == b"tref":
                        box[q + 4:q + 8] = b"free"
                kept.append(box)
            idx += 1
        else:
            kept.append(box)
    new_len = 8 + sum(len(b) for b in kept)
    shift = moov_len - new_len
    if shift < 0 or (shift == 0 and not explicit):
        return None

    # second pass: shift chunk offsets (stco / co64) by -shift
    def fix(box, start):
        for p, h, n, t in list(children(box, start, len(box))):
            if t in (b"trak", b"mdia", b"minf", b"stbl"):
                sub = box[p:p + n]
                fix(sub, h)
                box[p:p + n] = sub
            elif t == b"stco":
                cnt = struct.unpack(">I", box[p + 12:p + 16])[0]
                vals = struct.unpack(">%dI" % cnt, box[p + 16:p + 16 + 4 * cnt])
                box[p + 16:p + 16 + 4 * cnt] = struct.pack(">%dI" % cnt, *[v - shift for v in vals])
            elif t == b"co64":
                cnt = struct.unpack(">I", box[p + 12:p + 16])[0]
                vals = struct.unpack(">%dQ" % cnt, box[p + 16:p + 16 + 8 * cnt])
                box[p + 16:p + 16 + 8 * cnt] = struct.pack(">%dQ" % cnt, *[v - shift for v in vals])

    body = bytearray()
    for box in kept:
        if box[4:8] == b"trak":
            fix(box, 8)
        body += box
    new_moov = struct.pack(">I4s", 8 + len(body), b"moov") + bytes(body)
    layout = {"head": prefix + new_moov, "resume": moov_off + moov_len, "shift": shift}
    _layout_cache.clear()
    _layout_cache[key] = layout
    return layout


def mp4_faststart(path):
    return mp4_info(path)["faststart"]


def is_partial(real):
    return real.lower().endswith(PARTIAL_EXT) or os.path.dirname(real).lower().endswith(".download")


def finished_path(partial):
    """Where a browser will put the file once the download completes."""
    low = partial.lower()
    for ext in PARTIAL_EXT:
        if low.endswith(ext):
            return partial[: -len(ext)]
    parent = os.path.dirname(partial)
    if parent.lower().endswith(".download"):  # Safari: X.mp4.download/X.mp4 -> X.mp4
        return os.path.join(os.path.dirname(parent), os.path.basename(partial))
    return partial


def within(path, root):
    root = os.path.realpath(root)
    return path == root or path.startswith(root + os.sep)


def reconcile_links():
    """Links in inputs/ that point at in-progress downloads: follow the rename when the browser
    finishes, then move the finished file into inputs/ in place of the link."""
    for dirpath, _dirs, files in os.walk(INPUTS):
        for fn in files:
            link = os.path.join(dirpath, fn)
            if not os.path.islink(link):
                continue
            target = os.path.join(os.path.dirname(link), os.readlink(link))
            try:
                if not os.path.exists(target):
                    done = finished_path(target)
                    if done != target and os.path.isfile(done):
                        tmp = link + ".relink"
                        os.symlink(done, tmp)
                        os.replace(tmp, link)
                        target = done
                    else:
                        continue
                real = os.path.realpath(target)
                if not is_partial(real) and within(real, DOWNLOADS):
                    try:
                        os.replace(real, link)          # same disk: instant, link becomes the file
                    except OSError:
                        os.remove(link)
                        shutil.move(real, link)
                    print("hplayer: download finished, moved into inputs:", os.path.relpath(link, INPUTS))
            except OSError as e:
                print("hplayer: link check failed for %s: %s" % (link, e))


def guess_from_filename(stem):
    meta = {}
    m = EP_RE.search(stem) or EP_RE_X.search(stem)
    clean = lambda s: re.sub(r"[._]+", " ", s).strip(" -_.")
    if m:
        meta["season"] = int(m.group(1))
        meta["episode"] = int(m.group(2))
        series = clean(stem[: m.start()])
        if series:
            meta["series"] = series
        rest = clean(stem[m.end():])
        meta["title"] = rest or "Episode %d" % meta["episode"]
    else:
        meta["title"] = clean(stem)
    return meta


def find_sidecar(base, exts):
    for ext in exts:
        for cand in (base + ext, base + ext.upper()):
            if os.path.isfile(cand):
                return cand
    return None


_scan_cache: dict = {"key": None, "items": None}
_scan_lock = threading.Lock()


def scan_library():
    """Walk INPUTS, return list of items. Cached until any file mtime changes."""
    reconcile_links()
    entries = []
    for dirpath, dirnames, filenames in os.walk(INPUTS):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fn in filenames:
            if fn.startswith(".") or fn.endswith((".part", ".tmp")):
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            entries.append((full, st.st_mtime, st.st_size))
    key = tuple(sorted(entries))
    with _scan_lock:
        if _scan_cache["key"] == key:
            return _scan_cache["items"]

    items = []
    for full, _mtime, size in sorted(entries):
        base, ext = os.path.splitext(full)
        if ext.lower() not in VIDEO_EXT:
            continue
        rel = os.path.relpath(full, INPUTS)
        stem = os.path.basename(base)
        meta = guess_from_filename(stem)
        # folder name as series fallback: inputs/Breaking Bad/S01E01.mp4
        parent = os.path.dirname(rel)
        if "series" not in meta and "season" in meta and parent:
            meta["series"] = os.path.basename(parent)

        meta_path = find_sidecar(base, (".json",))
        meta_error = None
        if meta_path:
            try:
                with open(meta_path, encoding="utf-8") as f:
                    user_meta = json.load(f)
                if isinstance(user_meta, dict):
                    meta.update({k: v for k, v in user_meta.items() if v is not None})
            except (OSError, ValueError) as e:
                meta_error = str(e)

        item_id = rel.replace(os.sep, "/")
        q = quote(item_id)
        real = os.path.realpath(full)
        info = mp4_info(real) if ext.lower() in (".mp4", ".m4v", ".mov") else {"faststart": None, "total": None}
        audio_tracks = None
        if info["faststart"]:
            try:
                auds = [t for t in mp4_tracks(real) if t.get("type") == "soun"]
                if len(auds) > 1:
                    audio_tracks = [{"lang": t.get("lang") or "", "codec": t.get("codec") or "",
                                     "name": t.get("name") or "",
                                     "default": bool(t.get("enabled"))} for t in auds]
            except (OSError, struct.error):
                pass
        download = None
        if is_partial(real):
            job = GRABS.job_for(real)
            if job:
                download = dict(job.info(), source="browser")
                size = job.total or size
            else:
                total = info["total"]
                download = {"have": size, "total": total, "streamable": bool(total),
                            "source": os.path.basename(real)}
                size = total or size
        poster = find_sidecar(base, POSTER_EXT) or find_sidecar(os.path.join(os.path.dirname(full), "folder"), POSTER_EXT)
        subs = [{"title": t or "Subtitles", "url": "/subs/" + quote(os.path.relpath(p, INPUTS).replace(os.sep, "/"))}
                for t, p in grab.sub_files(full)]
        voice = meta.get("voice") or series_voice(meta.get("series"))
        items.append({
            "id": item_id,
            "title": str(meta.get("title") or stem),
            "series": meta.get("series") or None,
            "season": _int_or_none(meta.get("season")),
            "episode": _int_or_none(meta.get("episode")),
            "year": meta.get("year"),
            "description": meta.get("description") or "",
            "size": size,
            "added": _mtime,
            "has_meta": bool(meta_path),
            "url": "/media/" + q,
            "poster": ("/file/" + quote(os.path.relpath(poster, INPUTS).replace(os.sep, "/"))) if poster else None,
            "subs": subs,
            # on by themselves: a file put there by hand, or the original voice-over (docs/ux.md)
            "subs_on": bool(subs) and (subs[0]["title"] == "Subtitles" or bool(ORIGINAL_VOICE.search(voice or ""))),
            "faststart": info["faststart"],
            "download": download,
            "voice": voice,
            "audio_tracks": audio_tracks,
            "audio": _int_or_none(meta.get("audio")) if meta.get("audio") not in (None, "") else
                     original_track(audio_tracks, voice),
            "meta_error": meta_error,
        })

    items.sort(key=library_order)
    with _scan_lock:
        _scan_cache["key"] = key
        _scan_cache["items"] = items
    return items


def library_order(i):
    return ((i["series"] or i["title"]).lower(),
            i["season"] if i["season"] is not None else 0,
            i["episode"] if i["episode"] is not None else 0,
            i["title"].lower())


def library_items():
    """Files on disk, the not-yet-downloaded episodes of series added from the extension, and films
    being downloaded whose start is not in yet (listed at once, "preparing": not playable yet)."""
    items = scan_library()
    have = {i["id"] for i in items}
    remote = SERIES.remote_items(have) + preparing_items(have)
    return mark_versions(sorted(items + remote, key=library_order) if remote else items)


def mark_versions(items):
    """The same film (title and year) in several voice-overs is one film: its files get a common "film"
    (the first one's id), and the pages show one card with the voice-overs inside."""
    films = {}
    for i in items:
        if not i["series"]:
            films.setdefault((recs._norm(i["title"]), str(i["year"] or "")), []).append(i["id"])
    of = {iid: ids[0] for ids in films.values() if len(ids) > 1 for iid in ids}
    return [dict(i, film=of[i["id"]]) if i["id"] in of else i for i in items] if of else items


def preparing_items(present_ids):
    """Films added to the download that are not playable yet: the viewer sees what they added right away
    (a cold CDN can take minutes to give a file's start), with how much is in."""
    out = []
    for job in list(GRABS.jobs.values()):
        iid = job.name.replace(os.sep, "/")
        if job.linked or job.source or iid in present_ids or job.status in ("done", "cancelled"):
            continue
        info = job.info()
        out.append({"id": iid, "title": job.meta.get("title") or os.path.splitext(os.path.basename(job.name))[0],
                    "series": None, "season": None, "episode": None, "year": job.meta.get("year"),
                    "description": job.meta.get("description") or "", "size": 0, "added": job.created,
                    "voice": job.meta.get("voice"),
                    "has_meta": False, "url": "/media/" + quote(iid), "poster": None, "subs": [],
                    "faststart": True, "audio_tracks": None, "audio": None, "meta_error": None,
                    "download": dict(info, source="browser", streamable=False, preparing=True)})
    return out


ORIGINAL_VOICE = re.compile(r"original|оригинал", re.I)
NATIVE_LANGS = ("rus", "ukr", "und", "")   # a dubbed track; "und": no language set


def default_audio(full):
    """The audio track a request without ?a= gets: the one chosen in the admin page, else the original
    one for an original voice-over (original_track), else None (the file's own default). The TV may ask
    with stale data: an episode started before it was downloaded has no track list on the TV yet."""
    meta = {}
    mp = find_sidecar(os.path.splitext(full)[0], (".json",))
    if mp:
        try:
            with open(mp, encoding="utf-8") as f:
                meta = json.load(f) or {}
        except (OSError, ValueError):
            meta = {}
    if not isinstance(meta, dict):
        return None
    if meta.get("audio") not in (None, ""):
        return _int_or_none(meta.get("audio"))
    try:
        auds = [t for t in mp4_tracks(os.path.realpath(full)) if t.get("type") == "soun"]
    except (OSError, struct.error):
        return None
    return original_track(auds, meta.get("voice") or series_voice(meta.get("series")))


def series_voice(name):
    """The voice-over a series was added in (episodes downloaded before the voice was written next to them)."""
    sub = next((x for x in SERIES.subs if x["name"] == name), None) if name else None
    return sub.get("voice") if sub else None


def original_track(tracks, voice):
    """The audio track to play by default for a file downloaded in the voice-over `voice`, or None.
    The site's "English (Original)" file carries the Russian dub first (the enabled one) and the
    original as a second, disabled track (seen live): with the original voice-over picked, the first
    track in another language is the one meant."""
    if not voice or not ORIGINAL_VOICE.search(voice) or not tracks or len(tracks) < 2:
        return None
    return next((i for i, t in enumerate(tracks) if (t.get("lang") or "").lower() not in NATIVE_LANGS), None)


def _int_or_none(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- progress

_progress_lock = threading.Lock()


def load_progress():
    try:
        with open(PROGRESS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_progress(item_id, position, duration):
    """Also counts views: a title watched to the credits, started again from the beginning and
    watched past a quarter is watched again, a strong like for the recommendations (recs.seeds_from).
    Opening a watched title and leaving at once is not a view."""
    with _progress_lock:
        data = load_progress()
        old = data.get(item_id) or {}
        views, again = old.get("views") or 0, bool(old.get("again"))
        d = float(duration or 0)
        if series.is_watched(old) and float(position) < 0.1 * d:
            again = True
        if again and d and float(position) >= 0.25 * d:
            views, again = views + 1, False
        data[item_id] = {"position": float(position), "duration": float(duration), "updated": time.time()}
        at = CREDITS.get(item_id, d)
        if at is not None:   # kept here: "watched" must outlive the file
            data[item_id]["credits"] = at
        if views:
            data[item_id]["views"] = views
        if again:
            data[item_id]["again"] = True
        write_json(PROGRESS_FILE, data)



def credits_found(item_id, duration, at):
    """The credits of a file already started: what was watched by the old rule stays watched."""
    with _progress_lock:
        data = load_progress()
        p = data.get(item_id)
        if not p or abs((p.get("duration") or 0) - duration) > 3:
            return
        new = dict(p, credits=at)
        if series.is_watched(p) and not series.is_watched(new):
            return
        data[item_id] = new
        write_json(PROGRESS_FILE, data)


def complete_files():
    """[(id, path)] of the videos that are all there: the credits are looked for in these."""
    out = []
    for i in scan_library():
        path = os.path.realpath(os.path.join(INPUTS, *i["id"].split("/")))
        if not is_partial(path) and path.lower().endswith((".mp4", ".m4v", ".mov")):
            out.append((i["id"], path))
    return out


def clear_progress(item_id):
    with _progress_lock:
        data = load_progress()
        if data.pop(item_id, None) is not None:
            write_json(PROGRESS_FILE, data)


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


META_KEYS = ("title", "series", "season", "episode", "year", "description", "audio", "voice")
SOURCE_KEYS = ("voice", "page", "embed")   # written by the download: an edit that does not name them keeps them


def safe_name(name):
    name = os.path.basename(name.replace("\\", "/")).strip()
    name = re.sub(r'[\x00-\x1f/:]', "_", name)
    return "" if name in ("", ".", "..") or name.startswith(".") else name


def safe_folder(folder):
    parts = [safe_name(p) for p in folder.replace("\\", "/").split("/")]
    return os.path.join(*[p for p in parts if p]) if any(parts) else ""


def prune_empty_dirs(d):
    root = os.path.realpath(INPUTS)
    d = os.path.realpath(d)
    while d.startswith(root + os.sep):
        try:
            leftovers = [f for f in os.listdir(d) if f != ".DS_Store"]
            if leftovers:
                return
            for f in os.listdir(d):
                os.remove(os.path.join(d, f))
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


# --------------------------------------------------------------------------- deleting
# An episode that downloads again when played is erased. A film, or a file the user put there, cannot be brought
# back: deleted from the TV it is moved to inputs/.trash/<time>/files/<its path> first (same disk: instant).

KEEP_DELETED_DAYS = float(os.environ.get("HPLAYER_KEEP_DELETED_DAYS", "3"))
DELETE_LOCK = threading.RLock()


def is_video(path):
    return os.path.splitext(path)[1].lower() in VIDEO_EXT


def item_files(full):
    """The video and the files beside it that belong to it (.json, poster, subtitles)."""
    base = os.path.splitext(full)[0]
    side = [find_sidecar(base, (ext,)) for ext in (".json",) + POSTER_EXT] + [p for _t, p in grab.sub_files(full)]
    return [f for f in [full] + side if f and os.path.lexists(f)]


def take_off(files, entry=None):
    """Erase files of the library, or move them into an entry of the bin."""
    for f in files:
        if entry:
            dest = os.path.join(entry, "files", os.path.relpath(f, INPUTS))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.rename(f, dest)
        else:
            os.remove(f)
    for d in {os.path.dirname(f) for f in files}:
        prune_empty_dirs(d)


def delete_from_library(item_id=None, show=None, by=""):
    """What the TV may ask for: one episode, one film (all its voice-overs) or a whole series (its subscription
    and downloads too). Only what the library lists, so a path to anything else is refused."""
    with DELETE_LOCK:
        items = library_items()
        if show:
            hit = [i for i in items if i["series"] == show]
        else:
            it = next((i for i in items if i["id"] == item_id), None)
            hit = [i for i in items if i is it or (it.get("film") and i.get("film") == it["film"])] if it else []
        here = [i for i in hit if not (i["download"] or {}).get("remote")]
        if not (hit if show else here):
            raise ValueError("it is not in the library any more")
        remember_watched([i["id"] for i in hit])
        again = {i["id"] for i in here if SERIES.comes_back(i["id"])}
        path = lambda i: os.path.join(INPUTS, *i["id"].split("/"))
        folders = {os.path.dirname(path(i)) for i in here}
        sub = SERIES.by_name(show) if show else None
        if sub:
            folder = SERIES.remove(sub["id"])
            GRABS.drop_series(folder)
            folders.add(os.path.join(INPUTS, folder))
        entry, kept = None, set()
        for i in here:
            for job in [j for j in list(GRABS.jobs.values())
                        if j.name.replace(os.sep, "/") == i["id"] and j.status not in ("done", "cancelled")]:
                GRABS.cancel(job.key)       # removes the link and the partial file
            if i["download"] or i["id"] in again:
                take_off(item_files(path(i)))
                continue
            if not entry:
                entry = os.path.join(INPUTS, ".trash", str(time.time_ns() // 1000))
                write_json(os.path.join(entry, "info.json"), {"title": show or i["title"] if show or not i["series"] else
                                                              "%s · %s" % (i["series"], i["title"])})
            take_off(item_files(path(i)), entry)
            kept.add(i["id"])
        for i in hit:
            SERIES.drop_new(i["id"])        # deleted before it was started: must not download ahead again
            if i["id"] not in kept and (show or i["id"] not in again):
                clear_progress(i["id"])     # else it is forgotten when the bin is emptied, or stays "watched"
        for d in folders if show else ():   # the series' poster, unless other videos are left there
            if d != INPUTS and not any(is_video(f) for _d, _s, fs in os.walk(d) for f in fs):
                take_off([f for f in (find_sidecar(os.path.join(d, "folder"), (e,)) for e in POSTER_EXT) if f], entry)
                prune_empty_dirs(d)
        print("hplayer: deleted%s: %s (%d MB%s)" % (" from " + by if by else "", show or hit[0]["id"],
              sum(i["size"] for i in here) >> 20, ", %d file(s) kept in the bin" % len(kept) if kept else ""))
        purge_bin()                         # nearly full: the space is needed now
        return {"ok": True, "restorable": bool(entry) and os.path.isdir(entry)}


def bin_entries():
    """[(id, folder)], oldest first; the id is the time of the deletion in microseconds."""
    root = os.path.join(INPUTS, ".trash")
    try:
        ids = [n for n in os.listdir(root) if re.fullmatch(r"[0-9]+", n)]
    except OSError:
        return []
    return [(n, os.path.join(root, n)) for n in sorted(ids, key=int)]


def bin_files(entry):
    """[(file in the bin, where it was inside inputs/)]"""
    root = os.path.join(entry, "files")
    return [(os.path.join(d, f), os.path.relpath(os.path.join(d, f), root))
            for d, _s, fs in os.walk(root) for f in fs if f != ".DS_Store"]


def bin_list():
    out = []
    for eid, entry in bin_entries():
        files, at = bin_files(entry), int(eid) / 1e6
        out.append({"id": eid, "title": grab.read_sidecar(os.path.join(entry, "info.json")).get("title") or "?", "at": at,
                    "until": at + KEEP_DELETED_DAYS * 86400, "files": len(files),
                    "size": sum(os.lstat(f).st_size for f, _rel in files)})
    return out


def restore_from_bin(eid):
    with DELETE_LOCK:
        entry = dict(bin_entries()).get(eid)
        if not entry:
            raise FileNotFoundError("it is not in the bin any more")
        files = [(f, os.path.join(INPUTS, rel)) for f, rel in bin_files(entry)]
        taken = next((dest for _f, dest in files if is_video(dest) and os.path.lexists(dest)), None)
        if taken:
            raise FileExistsError("already in the library: %s" % os.path.relpath(taken, INPUTS))
        for f, dest in files:
            if not os.path.lexists(dest):   # a poster that is there now stays
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                os.rename(f, dest)
        shutil.rmtree(entry)


def purge_bin():
    """Erase what was deleted KEEP_DELETED_DAYS ago; with the disk nearly full the oldest go now."""
    with DELETE_LOCK:
        free = shutil.disk_usage(INPUTS).free
        for eid, entry in bin_entries():
            if time.time() - int(eid) / 1e6 < KEEP_DELETED_DAYS * 86400 and free >= series.MIN_FREE_GB * 1024 ** 3:
                break                       # the ones after it are newer
            files = bin_files(entry)
            size = sum(os.lstat(f).st_size for f, _rel in files)
            shutil.rmtree(entry, ignore_errors=True)
            free += size
            for rel in (rel.replace(os.sep, "/") for _f, rel in files if is_video(rel)):
                if not os.path.lexists(os.path.join(INPUTS, rel)) and not SERIES.find(rel):   # not put there again
                    clear_progress(rel)
            print("hplayer: bin: erased for good: %s (%d MB)" % (", ".join(rel for _f, rel in files if is_video(rel)), size >> 20))


def list_downloads():
    """Videos in ~/Downloads, finished or still downloading."""
    out = []
    try:
        names = os.listdir(DOWNLOADS)
    except OSError as e:
        return {"dir": DOWNLOADS, "error": str(e), "items": []}
    linked = set()
    for dirpath, _d, files in os.walk(INPUTS):
        for fn in files:
            p = os.path.join(dirpath, fn)
            if os.path.islink(p):
                linked.add(os.path.realpath(p))
    for name in names:
        if name.startswith("."):
            continue
        path = os.path.join(DOWNLOADS, name)
        if os.path.isdir(path):
            if not name.lower().endswith(".download"):
                continue
            inner = os.path.join(path, name[: -len(".download")])
            if not os.path.isfile(inner):
                continue
            real = inner
        elif os.path.isfile(path):
            real = path
        else:
            continue
        final_name = os.path.basename(finished_path(real))
        if os.path.splitext(final_name)[1].lower() not in VIDEO_EXT:
            continue
        partial = is_partial(real)
        try:
            st = os.stat(real)
        except OSError:
            continue
        info = mp4_info(real) if final_name.lower().endswith((".mp4", ".m4v", ".mov")) else {"faststart": None, "total": None}
        out.append({
            "name": name, "video_name": final_name, "size": st.st_size, "mtime": st.st_mtime,
            "partial": partial, "total": info["total"] if partial else st.st_size,
            "streamable": (not partial) or bool(info["total"]),
            "faststart": info["faststart"], "imported": os.path.realpath(real) in linked,
        })
    out.sort(key=lambda d: -d["mtime"])
    return {"dir": DOWNLOADS, "items": out}


def import_download(name, folder):
    """Finished file: move it into inputs/. Still downloading: link it, it moves itself when done."""
    name = safe_name(name)
    src = os.path.join(DOWNLOADS, name)
    if not name or not os.path.exists(src):
        raise FileNotFoundError(name)
    if os.path.isdir(src):  # Safari
        src = os.path.join(src, name[: -len(".download")])
    final_name = os.path.basename(finished_path(src))
    if os.path.splitext(final_name)[1].lower() not in VIDEO_EXT:
        raise ValueError("not a video")
    dest_dir = os.path.join(INPUTS, safe_folder(folder))
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, final_name)
    if os.path.lexists(dest):
        raise FileExistsError(final_name)
    if is_partial(src):
        os.symlink(src, dest)
        mode = "linked"
    else:
        shutil.move(src, dest)
        mode = "moved"
    return {"ok": True, "id": os.path.relpath(dest, INPUTS).replace(os.sep, "/"), "mode": mode}


class Remote:
    """Mac -> TV command channel. The TV page polls; the admin page pushes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seq = 0
        self.cmd = None
        self.tv = None  # last status reported by the TV

    def push(self, cmd):
        with self.lock:
            self.seq += 1
            self.cmd = dict(cmd, seq=self.seq, at=time.time())
            return self.seq

    def poll(self):
        with self.lock:
            return {"seq": self.seq, "cmd": self.cmd}

    def set_status(self, st, ip):
        with self.lock:
            self.tv = dict(st, ip=ip, at=time.time())

    def status(self):
        with self.lock:
            tv = dict(self.tv) if self.tv else None
        if tv:
            tv["age"] = time.time() - tv["at"]
        return {"tv": tv}


REMOTE = Remote()

AWAKE_GRACE = 15 * 60    # keep the Mac awake this long after the last sign of use
AWAKE_ALWAYS = os.environ.get("HPLAYER_AWAKE", "").strip().lower() == "always"


class Awake:
    """Keeps the Mac from idle-sleeping (caffeinate) while hplayer is in use: the TV page is open (it
    reports every 2 s, paused or not) or a download runs, plus AWAKE_GRACE. The start counts as use."""

    def __init__(self, downloading, always=AWAKE_ALWAYS):
        self.downloading, self.always = downloading, always
        self.proc = None
        self.touch()

    def touch(self):
        self.last = time.monotonic()

    def wanted(self):
        if self.downloading():
            self.touch()
        return self.always or time.monotonic() - self.last < AWAKE_GRACE

    def step(self):
        held = self.proc is not None and self.proc.poll() is None
        want = self.wanted()
        if want and not held:      # -w: it goes away with the server, however that ends
            self.proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        elif held and not want:
            self.proc.terminate()
            self.proc.wait()
            self.proc = None

    def loop(self):
        while True:
            try:
                self.step()
            except Exception as e:   # never let it kill the server
                print("hplayer: keeping the Mac awake failed:", e)
            time.sleep(15)


# What another device on the network (the TV) may call. Everything else is for this Mac only.
TV_GET = ("/", "/index.html", "/tv", "/favicon.png", "/api/library", "/api/remote/poll", "/api/recs", "/api/search",
          "/api/like/lookup",                     # a library title as a TMDB title, for "More like this"
          "/api/find", "/api/find/status",
          "/api/voices")                          # the voice-overs of a series or film in the library
TV_GET_PREFIX = ("/media/", "/file/", "/subs/")
TV_POST = ("/api/progress", "/api/remote/status", "/api/recs/hide", "/api/recs/watched",   # feedback on the TV
           "/api/recs/signal",                    # what the viewer does with the suggestions (recs.Recs.signal)
           "/api/like/questions", "/api/like/titles",   # "More like this" on the title page
           "/api/recs/later",                     # "Later" on the title page
           "/api/voice",                          # switch to one of them, by its name
           "/api/find/voices", "/api/find/add")   # search on the TV: by the id of a result this server found
PAIRED_POST = ("/api/library/delete",             # only the TV paired with this Mac, not the rest of the network
               "/api/recs/rate")                  # it may end up in the viewer's public profile
NOT_PAIRED = "the Mac could not check that this is its paired TV. Restart the server on the Mac or pair the TV again"


def client_ok(addr, method, path):
    """No login, so the client address is the boundary: loopback manages the server, the LAN only
    watches. Without this any device at home could delete files or make us fetch arbitrary URLs.
    Between the two: the paired TV, which proves it is that TV, may delete from the library and rate."""
    if ipaddress.ip_address(addr).is_loopback:
        return True
    if method == "POST":
        return path in TV_POST or (path in PAIRED_POST and may_delete(addr))
    return path in TV_GET or path.startswith(TV_GET_PREFIX)


def may_delete(addr, ask=True):
    """This Mac and the paired TV. ask=False: by the address only, good enough to show the buttons."""
    import tv
    return ipaddress.ip_address(addr).is_loopback or tv.paired_at(addr, ask)


def tv_open(path):
    """Open this server's TV page on the TV (tv.py: LG or Samsung): in our app when it is installed
    there, else in the TV's browser."""
    import tv
    if not path.startswith("/"):
        path = "/" + path
    url = "http://%s:%d%s" % (local_ips()[0], PORT, path)
    t = tv.find()
    try:
        power = t.power_on()      # off or screen off: wake it first, then open the page
        if not t.ws:
            t.connect(pair_wait=30)
        opened = t.open_url(url)
    finally:
        t.close()
    if power == "saver":   # the screen lights on a key press only: once our page is in front
        threading.Thread(target=tv_wake_screen, daemon=True).start()
    m = re.match(r"/(?:\?[^#]*)?#play/([^@]+)", path)
    if not opened and m:   # the TV only brought its browser up: start the video once our page is there
        threading.Thread(target=play_when_online, args=(unquote(m.group(1)),), daemon=True).start()
    return {"ok": True, "url": url, "tv": t.host, "power": power, "opened": opened, "app": t.in_app}


def tv_wake_screen(wait=15):
    """The TV dimmed into power saving ("press any button to turn on the screen") and refuses to light
    the screen over the network: press BLUE, a key nothing on our page uses, once the browser or our app
    is in front (never blind, see tv.py button())."""
    import tv
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(1.5)
        t = tv.find()
        try:
            t.connect(pair_wait=5)
            if "button" in t.features and t.browser_in_front():
                t.button("BLUE")
                return True
        except Exception as e:
            print("hplayer: could not wake the TV screen:", e)
        finally:
            t.close()
    return False


def play_when_online(item_id, wait=30):
    asked = time.time()
    while time.time() - asked < wait:
        tv = REMOTE.status()["tv"]
        if tv and tv["at"] > asked:
            time.sleep(2)   # the page ignores the command it finds on its first poll
            return REMOTE.push({"cmd": "play", "id": item_id})
        time.sleep(0.5)


FS_KEY = os.environ.get("HPLAYER_FS_KEY", "ENTER")   # the LG browser counts only OK as a user action; the page
                                                      # swallows OK while not fullscreen (see web/index.html)


def tv_fullscreen(since, wait=30):
    """Browsers allow fullscreen only after a user action, and the TV page turns it on at the first key
    press. Once the freshly opened page reports in, press a key for the viewer (via the webOS input
    socket that counts as a real key press) unless the page is fullscreen already."""
    import tv
    if "button" not in tv.find().features:   # this TV has no way to press a key for the viewer
        return
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(1)
        st = REMOTE.status().get("tv") or {}
        if st.get("at", 0) <= since + 1 or st.get("hidden"):
            continue
        if st.get("fs"):
            return
        t = tv.find()
        try:
            t.connect(pair_wait=5)
            # Never press blind: on webOS's own screens OK accepts whatever dialog is up (a firmware
            # update prompt got accepted that way once). Only when the browser is in front.
            if not t.browser_in_front():
                print("hplayer: not pressing %s for fullscreen: the browser is not on screen" % FS_KEY)
                continue
            if hasattr(t, "click_page"):   # reaches the page even when the browser's bar has focus
                t.click_page()
            else:
                t.button(FS_KEY)
        except Exception as e:
            print("hplayer: fullscreen key press failed:", e)
        finally:
            t.close()
        return


def tv_play(item_id):
    """'▶ On TV': if our page is on the TV screen, tell it to play; otherwise (TV on its home screen,
    another app, our page in a background tab) open the browser on the video. The page keeps polling
    in the background on webOS, so 'it reported recently' alone does not mean it is visible."""
    st = REMOTE.status().get("tv") or {}
    page_live = st.get("age", 1e9) < 6 and not st.get("hidden")
    if page_live:
        import tv
        try:
            t = tv.find()
            try:
                t.connect(pair_wait=5)
                page_live = t.browser_in_front()
            finally:
                t.close()
        except Exception as e:   # TV API unreachable: trust the page
            print("hplayer: could not ask the TV what is on screen:", e)
    if page_live:
        return {"ok": True, "via": "page", "seq": REMOTE.push({"cmd": "play", "id": item_id})}
    return dict(tv_open_fullscreen("/#play/" + quote(item_id, safe="")), via="open")


def tv_keep_front(url, wait=25):
    """Right after waking up webOS puts its home screen over everything, the browser or app we just
    opened included. Until it stays in front, open the page again (the same tab, or the running app)."""
    import tv
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(4)
        t = tv.find()
        try:
            t.connect(pair_wait=5)
            if t.browser_in_front():
                return
            print("hplayer: TV put its home screen over the player, opening it again")
            t.open_url(url)
        except Exception as e:
            print("hplayer: could not bring the player to front:", e)
        finally:
            t.close()


TV_BUTTON_APP = os.environ.get("HPLAYER_TV_BUTTON_APP", "ui30")   # Rakuten TV: its remote button opens hplayer; "" = off


def tv_button_fire(app):
    import tv
    t = tv.find()
    try:
        t.connect(pair_wait=5)
        t.close_app(app)
    except Exception:
        pass
    finally:
        t.close()
    tv_open_fullscreen("/?r=%d" % time.time())   # the home screen: "Continue" is its first row


def tv_button_loop():
    """Turn a remote button we don't need into an hplayer button: when the app it launches comes to the
    front, close it and open hplayer's home screen. webOS gives no key events for app
    buttons, but it pushes which app is in front (a subscription: no polling, no traffic while idle)."""
    if not TV_BUTTON_APP:
        return
    import tv
    if not tv.load_conf().get("key") or "apps" not in tv.find().features:
        return   # not paired, or a TV that does not say which app is in front
    last_fired = last_search = 0.0
    while True:
        t = None
        try:
            t = tv.find(timeout=5)
            if not t.reachable(timeout=2):
                if time.time() - last_search > 60:   # off, or at a new address: a search is dearer than a probe
                    last_search = time.time()
                    if t.relocate():
                        continue
                t = None
                time.sleep(10)
                continue
            t.connect(pair_wait=5)
            # the TV pushes an event when the app in front changes: nothing is sent while idle
            for app in t.watch_apps():
                if app == TV_BUTTON_APP and time.time() - last_fired > 10:
                    last_fired = time.time()
                    print("hplayer: %s opened on the TV: switching to hplayer" % app)
                    threading.Thread(target=tv_button_fire, args=(app,), daemon=True).start()
        except Exception:          # TV went off, network hiccup: reconnect later
            time.sleep(5)
        finally:
            if t:
                t.close()


def tv_open_fullscreen(path):
    since = time.time()
    r = tv_open(path)

    def after():
        if r.get("power") == "woke":
            tv_keep_front(r["url"])
        if not r.get("app"):   # an app is fullscreen already, and a pointer click would only bring the pointer up
            tv_fullscreen(since)
    threading.Thread(target=after, daemon=True).start()
    return r


# --------------------------------------------------------------------------- search (the TV)

FOUND = {}             # result id -> (source module, result): the TV names a result by id, never by URL
FOUND_LOCK = threading.Lock()
FOUND_N = [0]
COOKIES = os.path.join(STATE_DIR, "cookies.json")   # per site, as the extension last sent them (owner-only)


def remember_cookie(url, cookie):
    host = urlparse(url or "").netloc
    if not host or not cookie:
        return
    with FOUND_LOCK:
        try:
            with open(COOKIES, encoding="utf-8") as f:
                jar = json.load(f)
        except (OSError, ValueError):
            jar = {}
        if jar.get(host) == cookie:
            return
        jar[host] = cookie
        tmp = COOKIES + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(jar, f)
        os.replace(tmp, COOKIES)


def site_cookie(url):
    """The site's cookies (a source may need the account to search or to get links): what the extension
    sent last for that host, else what a series from that site was added with."""
    host = urlparse(url or "").netloc
    try:
        with open(COOKIES, encoding="utf-8") as f:
            c = json.load(f).get(host)
        if c:
            return c
    except (OSError, ValueError):
        pass
    for sub in reversed(SERIES.subs):
        if sub.get("cookie") and urlparse(sub.get("page") or sub.get("embed") or "").netloc == host:
            return sub["cookie"]
    return None


BROWSER_PAGES = {}     # request id -> {"ev": Event, "data": what the extension sent}


class Unconfirmed(OSError):
    """The page was asked to send something and its answer never came: it may have gone through."""


def browser_page(url, wait=25, steps=None):
    """A page as Chrome on the Mac gets it, for a site that lets only a real browser in (a bot wall):
    opened in a background tab tagged #hplayer-fetch=<id>; the extension sends back its HTML and
    iframes and closes the tab. {"html", "frames", "url"}; OSError when nothing came back.
    steps(page): a generator that yields requests for the page to make to its own site, with the
    viewer's session there ({"url", "method", "headers", "body"}), and gets each answer
    ({"status", "text"}); what it returns is returned instead of the page."""
    rid = os.urandom(6).hex()
    ev = threading.Event()
    hit = BROWSER_PAGES[rid] = {"ev": ev, "data": None, "steps": steps, "gen": None, "error": None}
    try:
        subprocess.Popen(["open", "-g", "-a", series.BROWSER, url.split("#")[0] + "#hplayer-fetch=" + rid])
        if not ev.wait(wait):
            close_browser_tab(rid)   # the extension did not take it: never leave tabs piling up
            if hit["gen"]:
                raise Unconfirmed("%s did not say how the request ended" % series.BROWSER)
            raise OSError("%s did not bring the page back in %d s: is it running, with the hplayer extension "
                          "(version %s or newer)?" % (series.BROWSER, wait, "1.4" if steps else "1.3"))
        if hit["error"]:
            raise hit["error"]
        return hit["data"]
    finally:
        BROWSER_PAGES.pop(rid, None)


def close_browser_tab(rid):
    """Close the tab browser_page() opened (by its tag only: the viewer's own tabs are never touched)."""
    script = ('tell application "%s"\nrepeat with w in windows\nrepeat with i from (count of tabs of w) to 1 by -1\n'
              'if URL of tab i of w contains "hplayer-fetch=%s" then close tab i of w\nend repeat\nend repeat\nend tell'
              % (series.BROWSER, rid))
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def browser_page_arrived(data):
    """What the extension sent: the page, or the answer to a request it made there. Returns the reply:
    {"ok", "request": the next request to make from the page, if any}."""
    hit = BROWSER_PAGES.get(str(data.get("id") or ""))
    if not hit:
        return {"ok": False}
    try:
        if hit["gen"]:
            r = data.get("response") or {}
            return {"ok": True, "request": hit["gen"].send({"status": int(r.get("status") or 0), "text": str(r.get("text") or "")})}
        hit["data"] = {"html": str(data.get("html") or ""), "url": str(data.get("url") or ""),
                       "frames": [str(f) for f in data.get("frames") or [] if isinstance(f, str)]}
        if hit["steps"]:
            gen = hit["steps"](hit["data"])
            req = next(gen)
            hit["gen"] = gen
            return {"ok": True, "request": req}
    except StopIteration as e:
        hit["data"] = e.value
    except Exception as e:      # raised again in the thread that waits in browser_page()
        hit["error"] = e
    hit["ev"].set()
    return {"ok": True}


def watched_day(key):
    """The day a film in the library was watched to the credits, for the diary; None if it was not. A film
    that ends after midnight belongs to the evening before."""
    prog, last = load_progress(), 0
    for it in library_items():
        p = prog.get(it["id"])
        if p and not it.get("series") and series.is_watched(p) and RECS.is_title(key, it["title"]):
            last = max(last, p.get("updated") or 0)
    return time.strftime("%Y-%m-%d", time.localtime(last - 5 * 3600)) if last else None


RATE_LOCK = threading.Lock()
RATE_FAILED = [0.0]


def send_ratings():
    """The films rated here, to the viewer's account (playlist.raters), one by one. Needs the browser with the
    extension, so what fails waits: until the next rating, or until the extension shows up (GET /api/sources)."""
    if not playlist.raters() or not RATE_LOCK.acquire(blocking=False):
        return
    try:
        while True:
            left = RECS.to_send()
            if not left:
                return
            key, film = left[0]
            try:
                playlist.rate(film, browser_page)
                RECS.sent(key, film)
            except Exception as e:       # signed out, no browser, the site changed, a broken module: the rest would fail too
                RATE_FAILED[0] = time.time()
                RECS.sent(key, film, str(e), isinstance(e, Unconfirmed))
                print("hplayer: rating not sent, will try again: %s" % e)
                return
    finally:
        RATE_LOCK.release()


def send_ratings_soon(again=False):
    """again: only a retry; every failed one may leave a tab open in the browser, so not more than every 10 minutes."""
    if not again or time.time() - RATE_FAILED[0] > 600:
        threading.Thread(target=send_ratings, daemon=True).start()


def tmdb_search(q):
    """Titles for the TV's search, shaped like the recommendations (the same card and title page);
    "have" says where it already is in the library."""
    api = recs.TMDB(recs.load_key(STATE_DIR))
    res = api.get("/search/multi", query=q, include_adult="false").get("results") or []
    lib = library_index()
    out = []
    for r in res:
        media = r.get("media_type")
        if media not in ("movie", "tv"):
            continue
        it = recs.present({"key": "%s:%d" % (media, r["id"]), "media": media, "id": r["id"], "raw": r, "because": {},
                           "genres": r.get("genre_ids") or [], "score": 0.0, "source": "search"})
        mark_have(it, lib)
        out.append(it)
    return out[:24]


def library_index():
    """{normalised title: where it is in the library}, to mark titles the TV shows ("▶ Play")."""
    lib = {}
    for it in library_items():
        name = it.get("series") or it.get("title")
        lib.setdefault(recs._norm(name), {"show": it["series"]} if it.get("series") else {"id": it["id"]})
    return lib


def mark_have(it, lib):
    have = lib.get(recs._norm(it.get("title"))) or lib.get(recs._norm(it.get("original_title")))
    if have:
        it["have"] = have
    return it


def like_item(d):
    """The title the TV pressed "More like this" on, from the request: only the fields the LLM reads."""
    item = {k: d.get(k) for k in ("key", "title", "original_title", "year", "media", "overview")}
    if not recs.KEY_RE.match(str(item["key"] or "")) or not str(item["title"] or "").strip():
        raise ValueError("no title")
    item["media"] = item["key"].split(":")[0]
    for k in ("title", "original_title", "overview"):
        item[k] = str(item[k] or "")[:600] or None
    return item


def find_on_sites(title, original=None, year=None, media=None):
    """The title on the sites local sources can search (docs/sources.md), by the title, else the original one."""
    found = []
    for q in [t for t in (title, original) if t]:
        found = playlist.search(q, year, media, site_cookie, browser_page)
        if found:
            break
    found = playlist.rank(found, (title, original), year, media)
    out = []
    with FOUND_LOCK:
        for mod, r in found:
            FOUND_N[0] += 1
            rid = str(FOUND_N[0])
            FOUND[rid] = (mod, dict(r))
            out.append({"id": rid, "title": r.get("title"), "year": r.get("year"), "kind": r.get("kind"),
                        "info": r.get("info") or "", "label": r.get("label") or "", "poster": r.get("poster")})
        for old in sorted(FOUND, key=int)[:-300]:
            del FOUND[old]
    return out


def _found(rid):
    with FOUND_LOCK:
        hit = FOUND.get(str(rid))
    if not hit:
        raise ValueError("search again: this result is gone")
    mod, r = hit
    if "_embed" not in r:
        r["_cookie"] = site_cookie(r["page"])
        r["_embed"] = playlist.player(mod, r["page"], r["_cookie"], browser_page)
    return r


def find_voices(rid):
    """What the TV offers before adding: the voice-overs (for a series: with how many episodes each)."""
    r = _found(rid)
    pl = playlist.fetch(r["_embed"], r["page"], r["_cookie"])
    r["_pl"] = pl
    count = {}
    if pl["kind"] == "series":
        for s in pl["seasons"]:
            for e in s["episodes"]:
                for v in e["voices"]:
                    count[v["title"]] = count.get(v["title"], 0) + 1
        voices = sorted(count, key=lambda t: -count[t])
        return {"kind": "series", "seasons": len(pl["seasons"]),
                "voices": [{"title": t, "episodes": count[t]} for t in voices]}
    return {"kind": "film", "voices": [{"title": v["title"]} for v in pl.get("voices") or []]}


def _tmdb_poster(url):
    """The TMDB poster the TV showed (only from TMDB's image host), as (bytes, ext)."""
    if not str(url or "").startswith(recs.IMG):
        return None
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            return r.read(), ".jpg"
    except OSError:
        return None


ADDS = {}   # add id -> {"state": "preparing" | "downloading" | "ready" | "error", "show" | "id" | "key", "error"}


def find_add_async(rid, voice, meta):
    """Answer the TV at once and add in the background: getting the link and the file size can take a
    cold CDN a minute, and the TV used to sit on "Adding…" with nothing to show. The TV then polls
    find_status(). A result that is gone (the server restarted) fails here, before any thread."""
    _found(rid)
    return start_add(lambda: find_add(rid, voice, meta))


def start_add(add):
    """Run add() (-> {"show"} or {"id", "key"}) in the background; {"add": id} for find_status()."""
    aid = os.urandom(6).hex()
    ADDS[aid] = {"state": "preparing", "at": time.time()}

    def run():
        try:
            ADDS[aid].update(add())
        except Exception as e:
            ADDS[aid].update(state="error", error=str(e) or e.__class__.__name__)
    threading.Thread(target=run, daemon=True).start()
    for old in [k for k, v in ADDS.items() if time.time() - v["at"] > 6 * 3600]:
        ADDS.pop(old, None)
    return {"ok": True, "add": aid}


def find_status(aid):
    """Where an add is: preparing (getting the link), downloading (how much is in), ready, error."""
    a = ADDS.get(aid)
    if not a:
        raise ValueError("unknown add")
    out = {k: v for k, v in a.items() if k != "at"}
    if a.get("show"):
        out["state"] = "ready"
    elif a.get("key"):
        job = GRABS.jobs.get(a["key"])
        if not job:
            out.update(state="error", error="the download is gone (cancelled?)")
        else:
            out.update(have=job.have(), total=job.total, speed=round(job.speed), note=job.note)
            if job.linked or job.status == "done":
                out["state"] = "ready"
            elif job.status in ("error", "expired"):
                out.update(state="error", error=job.error or job.status)
            else:
                out["state"] = "downloading"
    return out


def find_add(rid, voice, meta):
    """Add what the viewer picked: a series as a lazy series (episodes download as they are watched),
    a film as a download. Returns where the TV goes: {"show": name} or {"id": library id, "key": job}."""
    r = _found(rid)
    pl = r.get("_pl") or playlist.fetch(r["_embed"], r["page"], r["_cookie"])
    title = safe_name(str(meta.get("title") or r["title"])) or "Video"
    poster = _tmdb_poster(meta.get("poster"))
    if pl["kind"] == "series":
        sub = SERIES.add(r["_embed"], r["page"], title, str(voice or ""), 1080, poster, meta.get("overview"), r["_cookie"])
        return {"ok": True, "show": sub["name"], "state": "ready"}
    v = next((x for x in pl.get("voices") or [] if x["title"] == voice), None) or (pl.get("voices") or [None])[0]
    if not v:
        raise ValueError("the site lists no voice-over for this film")
    m = {"title": title, "year": _int_or_none(meta.get("year")), "description": meta.get("overview") or None}
    return add_film(r["_embed"], r["page"], r["_cookie"], v, m, poster)


def add_film(embed, page, cookie, v, meta, poster):
    """Download a film in the voice-over v (an item of its playlist): {"id": library id, "key": job}."""
    sizes = {}

    def size_of(u):
        sizes[u] = grab.remote_size(u, page)
        return sizes[u]
    url, _q = playlist.mp4_url(embed, v["data"], 1080, size_of, cookie)
    size = sizes.get(url)   # the answer the link was chosen by: asking a cold CDN again may get none
    same = next((i for i in scan_library() if size and i["size"] == size and not i.get("series")), None)
    if same:   # this very file is in the library already (same size to the byte): open it, never a second copy
        return {"ok": True, "id": same["id"], "state": "ready"}
    m = dict(meta, voice=v["title"], embed=embed)
    job, _created = GRABS.add(url, page, {k: x for k, x in m.items() if x}, poster, page=page)
    return {"ok": True, "id": job.info()["id"], "key": job.key, "state": "downloading"}


# ---------------------------------------------------------------- voice-overs of what is in the library

def film_playlist(full):
    """(embed, page, cookie, voices) of a film downloaded from a site, by what the download wrote next to
    it. ValueError when it did not come from a site or the site does not list it any more."""
    side = grab.read_sidecar(full)
    page, embed = str(side.get("page") or "").split("#")[0], side.get("embed")
    if not page and not embed:
        raise ValueError("hplayer does not know which site this file came from. "
                         "Add the film from the search in another voice-over: both will be one film here")
    cookie, err = site_cookie(page or embed), None

    def players():             # the player it came from, else a fresh one from its page (such links expire)
        yield embed
        for mod in playlist.sources() if page else []:
            yield playlist.player(mod, page, cookie, browser_page)
    try:
        for e in players():
            if not e or not playlist.is_embed(e):
                continue
            try:
                pl = playlist.fetch(e, page or None, cookie)
                if pl["kind"] == "film" and pl.get("voices"):
                    return e, page or None, cookie, pl["voices"]
            except (OSError, ValueError) as x:
                err = x
    except (OSError, ValueError) as x:
        err = x
    raise ValueError("the site did not list the voice-overs%s" % (": %s" % str(err)[:120] if err else ""))


def voice_target(d):
    """What a voice-over request is about, {"show": name} or {"id": library id}: (series or None, item or None)."""
    items = library_items()
    it = next((i for i in items if i["id"] == d.get("id")), None) if d.get("id") else None
    name = it["series"] if it else d.get("show")
    if not it and not any(i["series"] == name for i in items if name):
        raise ValueError("not in the library")
    return (SERIES.by_name(name) if name else None), it


def film_versions(it):
    return [i for i in library_items() if i["id"] == it["id"] or (it.get("film") and i.get("film") == it["film"])]


def voice_list(d):
    """The voice-overs the viewer can switch to: [{title, current, episodes | here}] and a note."""
    sub, it = voice_target(d)
    if sub:
        return {"kind": "series", "voices": SERIES.voices(sub), "note": SERIES.note.get(sub["id"])}
    if not it or it["series"]:
        return {"kind": "series", "voices": [], "note": "These episodes are plain files: hplayer knows no other voice-over for them"}
    out = [{"title": i["voice"] or "Voice-over not known", "id": i["id"], "here": True, "current": i["id"] == it["id"]}
           for i in film_versions(it)]
    note = None
    try:
        full = os.path.join(INPUTS, it["id"])
        have = {v["title"] for v in out}
        out += [{"title": v["title"], "here": False, "current": False} for v in film_playlist(full)[3] if v["title"] not in have]
    except ValueError as e:
        note = str(e)
    return {"kind": "film", "voices": out, "note": note}


def voice_set(d):
    """Switch: {"id"} to play now, or {"add": id} while a film's other voice-over is being prepared."""
    sub, it = voice_target(d)
    voice = str(d.get("voice") or "")
    if sub:
        SERIES.set_voice(sub, voice, it["id"] if it else None)
        return {"ok": True, "id": it["id"] if it else None}
    if not it or it["series"]:
        raise ValueError("no other voice-over is known for this")
    here = next((i for i in film_versions(it) if i["id"] == d.get("version") or (voice and i["voice"] == voice)), None)
    if here:
        return {"ok": True, "id": here["id"]}

    def add():
        embed, page, cookie, voices = film_playlist(os.path.join(INPUTS, it["id"]))
        v = next((x for x in voices if x["title"] == voice), None)
        if not v:
            raise ValueError("the site has no such voice-over")
        base = os.path.splitext(os.path.join(INPUTS, it["id"]))[0]
        return add_film(embed, page, cookie, v, {k: it.get(k) for k in ("title", "year", "description")},
                        find_sidecar(base, POSTER_EXT))
    return start_add(add)


# --------------------------------------------------------------------------- http

def srt_to_vtt(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
    return "WEBVTT\n\n" + text


class Handler(BaseHTTPRequestHandler):
    server_version = "hplayer/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("HPLAYER_VERBOSE"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers
    def _send_bytes(self, body, ctype, status=200, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                         "application/json; charset=utf-8", status)

    def _err(self, status, msg=""):
        self._send_bytes((msg or str(status)).encode(), "text/plain; charset=utf-8", status)

    def _resolve(self, rel):
        """Map a URL path segment to a file inside INPUTS (no traversal)."""
        rel = unquote(rel)
        full = os.path.normpath(os.path.join(INPUTS, rel))
        if not full.startswith(INPUTS + os.sep) or "/." in full[len(INPUTS):]:   # hidden: the library skips it, the bin
            return None
        real = os.path.realpath(full)
        # a link in inputs/ may point at a download in progress, nothing else outside inputs/
        if not (within(real, INPUTS) or within(real, DOWNLOADS) or within(real, GRAB_DIR)) or not os.path.isfile(real):
            return None
        return full

    # -- routing
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlparse(self.path).path
        if not self._host_ok(self.headers.get("Host")):
            return self._err(403, "unknown host name (add it to HPLAYER_HOSTS)")
        if not client_ok(self.client_address[0], "GET", path):
            return self._err(403, "only from the Mac itself: http://localhost:%d%s" % (PORT, path))
        try:
            if path in ("/", "/index.html", "/tv"):
                return self._static("index.html")
            if path in ("/admin", "/admin/"):
                return self._static("admin.html")
            if path == "/api/sources":          # for the browser extension: how to spot the players sources know
                send_ratings_soon(again=True)   # the extension is there: what waited for it can go
                return self._json({"sources": playlist.hints()})
            if path == "/api/recs":
                return self._json(recs_status())
            if path == "/api/like/lookup":        # ?title=&media=tv|movie&year=
                qs = parse_qs(urlparse(self.path).query)
                arg = lambda k: (qs.get(k) or [""])[0].strip()
                try:
                    if not arg("title") or arg("media") not in ("tv", "movie"):
                        raise ValueError("title and media (tv or movie) needed")
                    it = RECS.lookup(arg("title")[:200], arg("media"), _int_or_none(arg("year")))
                    if not it:
                        return self._err(404, "not found on TMDB")
                    return self._json(mark_have(dict(it), library_index()))
                except recs.NoKey as e:
                    return self._err(503, str(e))
                except ValueError as e:
                    return self._err(400, str(e))
                except OSError as e:
                    return self._err(502, str(e))
            if path == "/api/find/status":
                try:
                    return self._json(find_status((parse_qs(urlparse(self.path).query).get("add") or [""])[0]))
                except ValueError as e:
                    return self._err(404, str(e))
            if path == "/api/voices":             # ?show=<series> or ?id=<library id>
                qs = parse_qs(urlparse(self.path).query)
                try:
                    return self._json(voice_list({k: (qs.get(k) or [""])[0] for k in ("show", "id")}))
                except ValueError as e:
                    return self._err(404, str(e))
            if path in ("/api/search", "/api/find"):
                qs = parse_qs(urlparse(self.path).query)
                arg = lambda k: (qs.get(k) or [""])[0].strip()
                try:
                    if path == "/api/search":
                        return self._json({"items": tmdb_search(arg("q")) if arg("q") else [],
                                           "sites": bool(playlist.searchers())})
                    return self._json({"items": find_on_sites(arg("title"), arg("original"), _int_or_none(arg("year")),
                                                              arg("media") or None)})
                except recs.NoKey as e:
                    return self._err(503, str(e))
                except (OSError, ValueError) as e:
                    return self._err(502, str(e))
            if path == "/api/remote/poll":
                return self._json(REMOTE.poll())
            if path == "/api/remote/status":
                return self._json(REMOTE.status())
            if path == "/api/downloads":
                return self._json(list_downloads())
            if path == "/api/grabs":
                return self._json({"items": GRABS.list(), "queue": GRABS.queue_info(), "series": SERIES.info(),
                                   "new": sorted(SERIES.new_ids(load_progress()))})   # the Mac app announces them
            if path == "/api/tv":
                import tv
                c = tv.load_conf()
                return self._json({"ip": c.get("ip"), "kind": c.get("kind"), "paired": bool(c.get("key"))})
            if path == "/api/storage":
                return self._json(SERIES.storage(load_progress(), retention_protect()))
            if path == "/api/info":
                return self._json({"inputs": INPUTS, "urls": ["http://%s:%d" % (ip, PORT) for ip in local_ips()]})
            if path in ("/favicon.png", "/apple-touch-icon.png"):
                return self._static(path[1:])
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/library":
                progress = load_progress()
                new = SERIES.new_ids(progress)
                out = {"items": [dict(i, progress=progress.get(i["id"]), new=new.get(i["id"]), credits=CREDITS.get(i["id"])) for i in library_items()],
                       "shows": SERIES.shows()}
                if may_delete(self.client_address[0], ask=False):   # the TV page shows its delete buttons by this
                    free = shutil.disk_usage(INPUTS).free
                    out["delete"] = {"free": free, "low": free < series.MIN_FREE_GB * 1024 ** 3, "keep_days": KEEP_DELETED_DAYS}
                    for i in out["items"]:
                        if not (i["download"] or {}).get("remote"):
                            i["again"] = SERIES.comes_back(i["id"])
                return self._json(out)
            if path == "/api/trash":
                return self._json({"items": bin_list()})
            if path.startswith("/media/"):
                rel = path[len("/media/"):]
                full = self._resolve(rel)
                if not full and SERIES.find(unquote(rel)):
                    try:   # an episode that isn't downloaded yet: fetch it now, answer once it's playable
                        SERIES.ensure(unquote(rel))
                    except ValueError as e:
                        self.close_connection = True
                        return self._err(503, str(e))
                    full = self._resolve(rel)
                if not full:
                    return self._err(404)
                ext = os.path.splitext(full)[1].lower()
                layout = None
                if ext in (".mp4", ".m4v", ".mov"):
                    a = parse_qs(urlparse(self.path).query).get("a", [None])[0]
                    try:
                        layout = build_layout(os.path.realpath(full), int(a) if a not in (None, "") else default_audio(full))
                    except (OSError, ValueError, struct.error) as e:
                        print("hplayer: moov rewrite failed for %s: %s" % (full, e))
                return self._serve_file(full, VIDEO_EXT.get(ext, "application/octet-stream"), cache=True, layout=layout)
            if path.startswith("/file/"):
                full = self._resolve(path[len("/file/"):])
                if not full or not full.lower().endswith(POSTER_EXT):
                    return self._err(404)
                return self._serve_file(full, mimetypes.guess_type(full)[0] or "image/jpeg", cache=True)
            if path.startswith("/subs/"):
                full = self._resolve(path[len("/subs/"):])
                if not full or not full.lower().endswith(SUB_EXT):
                    return self._err(404)
                with open(full, "rb") as f:
                    raw = f.read()
                for enc in ("utf-8-sig", "cp1251", "latin-1"):
                    try:
                        text = raw.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                if full.lower().endswith(".srt"):
                    text = srt_to_vtt(text)
                return self._send_bytes(text.encode("utf-8"), "text/vtt; charset=utf-8")
            return self._err(404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("expected object")
        return data

    @staticmethod
    def _host_ok(netloc):
        """A name this server can really be reached by, not a DNS-rebinding domain pointed at us:
        an IP, localhost, a Bonjour name (mac.local), a one-label LAN name, or HPLAYER_HOSTS."""
        host = (urlparse("//" + (netloc or "")).hostname or "").lower()
        if not host:
            return False
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            pass
        return host == "localhost" or host.endswith(".local") or "." not in host or host in EXTRA_HOSTS

    def _origin_ok(self):
        """Block cross-site POSTs (any web page could otherwise drive the API): no Origin (curl,
        old TV browser), this server itself, or a browser extension."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        o = urlparse(origin)
        if o.scheme in ("chrome-extension", "moz-extension"):
            return True
        return o.netloc == self.headers.get("Host") and self._host_ok(o.netloc)

    def do_POST(self):
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        if (not self._host_ok(self.headers.get("Host")) or not self._origin_ok()
                or not client_ok(self.client_address[0], "POST", path)):
            self.close_connection = True   # the body was not read
            return self._err(403, NOT_PAIRED if path in PAIRED_POST else "")
        try:
            if path == "/api/upload":
                return self._upload(qs)
            if path == "/api/sidecar":
                return self._upload_sidecar(qs)
            data = self._read_json()
            if path == "/api/progress":
                item_id = str(data["id"])
                if not self._resolve(item_id):
                    return self._err(404)
                if data.get("clear"):
                    clear_progress(item_id)
                else:
                    save_progress(item_id, data.get("position", 0), data.get("duration", 0))
                    SERIES.prefetch_next(item_id)
                    if float(data.get("position") or 0) > 15:   # as for "Continue": opened by mistake is not started
                        SERIES.drop_new(item_id)
                # found while it plays (it was still downloading when the page got its library)
                return self._json({"ok": True, "credits": CREDITS.get(item_id, float(data.get("duration") or 0))})
            if path == "/api/meta":
                full = self._resolve(str(data["id"]))
                if not full:
                    return self._err(404)
                meta = {k: v for k, v in dict(data.get("meta") or {}).items()
                        if k in META_KEYS and v not in (None, "")}
                for k in ("season", "episode", "year", "audio"):
                    if k in meta:
                        meta[k] = _int_or_none(meta[k])
                        if meta[k] is None:
                            del meta[k]
                old = grab.read_sidecar(full)
                meta.update({k: old[k] for k in SOURCE_KEYS if old.get(k) and k not in dict(data.get("meta") or {})})
                write_json(os.path.splitext(full)[0] + ".json", meta)
                return self._json({"ok": True})
            if path == "/api/delete":
                full = self._resolve(str(data["id"]))
                if not full:
                    return self._err(404)
                remember_watched([str(data["id"])])
                job = GRABS.job_for(os.path.realpath(full))
                if job:
                    GRABS.cancel(job.key)   # removes the link and the partial file
                removed = item_files(full)
                take_off(removed)
                SERIES.drop_new(str(data["id"]))
                if not SERIES.comes_back(str(data["id"])):   # an episode that comes back stays watched, as after the auto-cleanup
                    clear_progress(str(data["id"]))
                prune_empty_dirs(os.path.dirname(full))
                return self._json({"ok": True, "removed": [os.path.relpath(f, INPUTS) for f in removed]})
            if path == "/api/library/delete":     # {id} (a film: with all its voice-overs) or {show}
                return self._json(delete_from_library(str(data.get("id") or ""), str(data.get("show") or ""),
                                                      self.client_address[0]))
            if path == "/api/trash/restore":
                try:
                    restore_from_bin(str(data["id"]))
                except FileNotFoundError as e:
                    return self._err(404, str(e))
                except FileExistsError as e:
                    return self._err(409, str(e))
                return self._json({"ok": True})
            if path == "/api/remote/cmd":
                cmd = str(data.get("cmd"))
                if cmd not in ("play", "pause", "resume", "toggle", "stop", "seek", "seekto", "audio", "subs", "next", "prev"):
                    return self._err(400, "bad cmd")
                if cmd == "play" and not self._resolve(str(data.get("id", ""))) and not SERIES.find(str(data.get("id", ""))):
                    return self._err(404)
                return self._json({"seq": REMOTE.push(data)})
            if path == "/api/remote/status":
                REMOTE.set_status(data, self.client_address[0])
                AWAKE.touch()
                job = GRABS.by_id(str(data.get("id") or "")) if data.get("view") == "player" else None
                lag = job.info() if job else None
                return self._json({"ok": True, "lag": {"page": lag["page"], "note": lag["note"]}
                                   if lag and lag["lag"] else None})
            if path == "/api/import":
                try:
                    return self._json(import_download(str(data.get("name", "")), str(data.get("folder", ""))))
                except FileExistsError as e:
                    return self._err(409, "already in the library: %s" % e)
                except FileNotFoundError as e:
                    return self._err(404, "no such file: %s" % e)
            if path == "/api/recs/hide":
                RECS.hide(str(data["key"]))
                return self._json({"ok": True})
            if path == "/api/recs/watched":       # "Already watched": out of the row, a seed later
                return self._json({"ok": RECS.watched(str(data["key"]))})
            if path == "/api/recs/signal":        # {events: [{key, kind, ...}]}: shown / open / back / find / add
                events = data.get("events")
                return self._json({"ok": True, "n": RECS.signal(events[:200] if isinstance(events, list) else [])})
            if path == "/api/recs/rate":          # {key, rating: 1-10, review}: kept here, then sent to the viewer's account
                try:
                    RECS.rate(data.get("key"), data.get("rating"), watched_day(str(data.get("key") or "")), data.get("review"))
                except recs.NoKey as e:
                    return self._err(503, str(e))
                except ValueError as e:
                    return self._err(400, str(e))
                except OSError as e:
                    return self._err(502, str(e))
                send_ratings_soon()
                return self._json({"ok": True})
            if path == "/api/recs/later":         # {key, on}: save a title for later, or take it off
                try:
                    return self._json({"ok": True, "on": RECS.later(str(data.get("key") or ""), bool(data.get("on", True)))})
                except recs.NoKey as e:
                    return self._err(503, str(e))
                except ValueError as e:
                    return self._err(400, str(e))
                except OSError as e:
                    return self._err(502, str(e))
            if path in ("/api/like/questions", "/api/like/titles"):   # {item, answers: [{q, picked}]}
                try:
                    item = like_item(dict(data.get("item") or {}))
                    if path == "/api/like/questions":
                        return self._json({"questions": RECS.like_questions(item)})
                    answers = [{"q": str(a.get("q") or "")[:80], "picked": [str(x)[:40] for x in (a.get("picked") or [])][:6]}
                               for a in (data.get("answers") or [])[:3] if isinstance(a, dict)]
                    lib = library_index()
                    return self._json({"items": [mark_have(it, lib) for it in
                                                 RECS.like(item, answers, library_items(), load_progress(), series.is_watched)]})
                except recs.NoKey as e:
                    return self._err(503, str(e))
                except ValueError as e:
                    return self._err(400, str(e))
                except OSError as e:
                    return self._err(502, str(e))
            if path == "/api/recs/history":       # {text}: a history page copied from a site or a JSON list, see recs.parse_import
                n = RECS.import_history(recs.parse_import(str(data.get("text") or "")))
                return self._json({"ok": True, "imported": n})
            if path == "/api/recs/refresh":
                return self._json(recs_status(force=True))
            if path == "/api/tv/play":
                item_id = str(data.get("id", ""))
                if not self._resolve(item_id) and not SERIES.find(item_id):
                    return self._err(404)
                return self._json(tv_play(item_id))
            if path == "/api/tv/open":
                return self._json(tv_open_fullscreen(str(data.get("path") or "/")))
            if path == "/api/grab/probe":
                return self._json(grab.probe(str(data["url"]), data.get("referer")))
            if path == "/api/grab/refresh":
                job = GRABS.refresh(str(data["url"]), data.get("referer"))
                return self._json({"ok": True, "job": job.info() if job else None})
            if path == "/api/grab":
                return self._grab(data)
            if path == "/api/browser/page":   # from the extension: a page hplayer asked Chrome to open
                return self._json(browser_page_arrived(data))
            if path == "/api/voice":          # {show | id, voice}
                out = voice_set(data)
                tv = REMOTE.status()["tv"] or {}
                if out.get("ok") and data.get("show") and tv.get("view") == "player" and tv.get("age", 1e9) < 10 and any(
                        i["id"] == tv.get("id") and i["series"] == data["show"] for i in library_items()):
                    # switched on the Mac while the TV plays it: the file under the player was replaced
                    REMOTE.push({"cmd": "reload", "id": tv["id"], "t": tv.get("position")})
                return self._json(out)
            if path == "/api/find/voices":
                return self._json(find_voices(data.get("id")))
            if path == "/api/find/add":
                return self._json(find_add_async(data.get("id"), data.get("voice"), dict(data.get("meta") or {})))
            if path == "/api/playlist":
                remember_cookie(data.get("page") or data.get("embed"), data.get("cookie"))
                return self._json(playlist.fetch(str(data["embed"]), data.get("page"), data.get("cookie")))
            if path == "/api/queue":
                if not playlist.is_embed(str(data["embed"])):
                    return self._err(400, "not a player page")
                eps = [e for e in data["episodes"] if isinstance(e, dict) and e.get("data")]
                n = GRABS.enqueue(str(data["embed"]), data.get("page"), safe_name(str(data["series"])) or "Series",
                                  int(data.get("quality") or 1080), eps, self._poster(data), data.get("description"))
                return self._json({"ok": True, "added": n})
            if path == "/api/queue/clear":
                GRABS.clear_queue()
                return self._json({"ok": True})
            if path == "/api/queue/refresh":
                embed, page = str(data["embed"]), data.get("page")
                return self._json({"ok": True, "updated": GRABS.refresh_embed(embed, page) + SERIES.refresh_embed(embed, page)})
            if path == "/api/series/add":
                remember_cookie(data.get("page") or data.get("embed"), data.get("cookie"))
                sub = SERIES.add(str(data["embed"]), data.get("page"), safe_name(str(data["name"])) or "Series",
                                 str(data.get("voice") or ""), int(data.get("quality") or 1080), self._poster(data),
                                 data.get("description"), data.get("cookie"))
                return self._json({"ok": True, "id": sub["id"], "episodes": sum(len(x["episodes"]) for x in sub["seasons"])})
            if path == "/api/series/download":
                return self._json({"ok": True, "queued": SERIES.prefetch([str(i) for i in data.get("ids") or []])})
            if path == "/api/series/remove":
                sub = next((s for s in SERIES.subs if s["id"] == str(data["id"])), None)
                if sub:
                    remember_watched([i["id"] for i in library_items() if i.get("series") == sub["name"]])
                folder = SERIES.remove(str(data["id"]))
                if not folder:
                    return self._err(404)
                cancelled = GRABS.drop_series(folder)
                removed = []
                full = os.path.join(INPUTS, folder) if data.get("files") else None
                if full and os.path.isdir(full) and not os.path.islink(full) and within(os.path.realpath(full), INPUTS) and os.path.realpath(full) != os.path.realpath(INPUTS):   # downloaded episodes, their .json, folder poster
                    for root, _dirs, files in os.walk(full):
                        for f in files:
                            path_ = os.path.join(root, f)
                            os.remove(path_)
                            removed.append(os.path.relpath(path_, INPUTS))
                            clear_progress(os.path.relpath(path_, INPUTS).replace(os.sep, "/"))
                    prune_empty_dirs(full)
                    if os.path.isdir(full) and not os.listdir(full):
                        os.rmdir(full)
                return self._json({"ok": True, "cancelled": cancelled, "removed": removed})
            if path == "/api/grab/cancel":
                GRABS.cancel(str(data["key"]))
                return self._json({"ok": True})
            return self._err(404)
        except (KeyError, ValueError, TypeError) as e:
            self.close_connection = True
            return self._err(400, str(e))
        except (OSError, RuntimeError) as e:
            self.close_connection = True
            return self._err(500, str(e))

    def _grab(self, data):
        """From the extension: {url, referer, meta: {title, year, ...}, poster: data URL}."""
        meta = {k: v for k, v in dict(data.get("meta") or {}).items() if k in META_KEYS and v not in (None, "")}
        for k in ("season", "episode", "year", "audio"):
            if k in meta:
                meta[k] = _int_or_none(meta[k])
                if meta[k] is None:
                    del meta[k]
        page = str(data.get("page") or "")
        page = page if page.startswith(("http://", "https://")) else None
        if data.get("embed") and playlist.is_embed(str(data["embed"])):   # its other voice-overs are there
            meta["embed"] = str(data["embed"])
        job, created = GRABS.add(str(data["url"]), data.get("referer"), meta, self._poster(data), page=page)
        return self._json({"ok": True, "created": created, "job": job.info()})

    @staticmethod
    def _poster(data):
        m = re.match(r"data:image/(jpeg|jpg|png|webp);base64,(.+)$", str(data.get("poster") or ""), re.S)
        return (base64.b64decode(m.group(2)), "." + m.group(1).replace("jpeg", "jpg")) if m else None

    def _upload(self, qs):
        """Raw-body upload (no multipart): POST /api/upload?name=file.mp4&folder=Show"""
        name = safe_name(qs.get("name", [""])[0])
        folder = safe_folder(qs.get("folder", [""])[0])
        ext = os.path.splitext(name)[1].lower()
        if not name or ext not in VIDEO_EXT and ext not in POSTER_EXT + SUB_EXT + (".json",):
            self.close_connection = True
            return self._err(400, "unsupported file type")
        dest_dir = os.path.join(INPUTS, folder)
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, name)
        if os.path.exists(dest) and qs.get("overwrite", ["0"])[0] != "1":
            self.close_connection = True
            return self._err(409, "already exists")
        self._receive_to(dest)
        rel = os.path.relpath(dest, INPUTS).replace(os.sep, "/")
        return self._json({"ok": True, "id": rel})

    def _upload_sidecar(self, qs):
        """POST /api/sidecar?id=<video id>&ext=.jpg  (poster or subtitles for a video)"""
        full = self._resolve(qs.get("id", [""])[0])
        ext = qs.get("ext", [""])[0].lower()
        if not full or ext not in POSTER_EXT + SUB_EXT:
            self.close_connection = True
            return self._err(400, "bad id or ext")
        base = os.path.splitext(full)[0]
        group = POSTER_EXT if ext in POSTER_EXT else SUB_EXT
        for old_ext in group:  # replace any previous poster / subs
            old = find_sidecar(base, (old_ext,))
            if old:
                os.remove(old)
        self._receive_to(base + ext)
        return self._json({"ok": True})

    def _receive_to(self, dest):
        n = int(self.headers.get("Content-Length") or -1)
        if n < 0:
            raise ValueError("Content-Length required")
        tmp = dest + ".part"
        try:
            with open(tmp, "wb") as f:
                remaining = n
                while remaining > 0:
                    buf = self.rfile.read(min(CHUNK, remaining))
                    if not buf:
                        raise ValueError("upload interrupted")
                    f.write(buf)
                    remaining -= len(buf)
            os.replace(tmp, dest)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    # -- files
    def _static(self, name):
        full = os.path.realpath(os.path.join(WEB_DIR, name))
        if not full.startswith(os.path.realpath(WEB_DIR) + os.sep) or not os.path.isfile(full):
            return self._err(404)
        with open(full, "rb") as f:
            body = f.read()
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._send_bytes(body, ctype)

    def _serve_file(self, full, ctype, cache=False, layout=None):
        """Serve a file with Range support. `layout` (see build_layout) serves a virtual file:
        layout["head"] followed by the real file from layout["resume"]. A growing download is
        served at its final size; reads past what exists wait for the browser to write more."""
        real = os.path.realpath(full)
        growing = is_partial(real)
        real_size = os.path.getsize(full)
        job = GRABS.job_for(real) if growing else None
        if job and not job.linked:
            self.close_connection = True
            return self._err(503, "the start of the file is still downloading")
        if growing:
            total = job.total if job else mp4_info(real)["total"]
            if not total:
                self.close_connection = True
                return self._err(503, "still downloading and moov is at the end: wait until it finishes")
            real_size = max(real_size, total)
        head, resume = (layout["head"], layout["resume"]) if layout else (b"", 0)
        size = len(head) + real_size - resume
        start, end = 0, size - 1
        status = 200
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
            if not m or (m.group(1) == "" and m.group(2) == ""):
                return self._range_error(size)
            if m.group(1) == "":  # suffix: last N bytes
                start = max(0, size - int(m.group(2)))
            else:
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            if start >= size or start > end:
                return self._range_error(size)
            status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        st = os.stat(full)
        tag = "%x-%x-%x" % (st.st_ino, size, layout["shift"] if layout else 0)
        if growing:
            self.send_header("ETag", '"g%s"' % tag)
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Last-Modified", self.date_time_string(st.st_mtime))
            self.send_header("ETag", '"%x-%s"' % (int(st.st_mtime), tag))
            self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-cache")
        self.end_headers()
        if self.command == "HEAD":
            return
        remaining = length
        if start < len(head):
            part = head[start:min(len(head), end + 1)]
            self.wfile.write(part)
            remaining -= len(part)
            start += len(part)
        if remaining <= 0:
            return
        with open(full, "rb") as f:
            f.seek(resume + start - len(head))
            idle_since = time.time()
            while remaining > 0:
                want = min(CHUNK, remaining)
                if job:  # sparse file: wait until this part is downloaded (and pull the download here)
                    want = job.wait_available(f.tell(), want, GROW_TIMEOUT)
                    if not want:
                        self.close_connection = True
                        break
                buf = f.read(want)
                if buf:
                    self.wfile.write(buf)
                    remaining -= len(buf)
                    idle_since = time.time()
                    continue
                # EOF: a growing download -> wait for the browser to write more (the open fd survives
                # the .crdownload -> .mp4 rename)
                if not growing or time.time() - idle_since > GROW_TIMEOUT:
                    self.close_connection = True
                    break
                time.sleep(0.25)

    def _range_error(self, size):
        self.send_response(416)
        self.send_header("Content-Range", "bytes */%d" % size)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # Large send buffer helps keep the Wi-Fi pipe full.
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
        except OSError:
            pass
        super().server_bind()


def local_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips) or ["127.0.0.1"]


def retention_protect():
    """Ids retention must not touch right now: what the TV plays and the episode after it."""
    tv = REMOTE.status().get("tv") or {}
    if not tv.get("id") or tv.get("age", 1e9) > 3600:
        return set()
    ids = [i["id"] for i in library_items()]
    out = {tv["id"]}
    if tv["id"] in ids and ids.index(tv["id"]) + 1 < len(ids):
        out.add(ids[ids.index(tv["id"]) + 1])
    return out


def devmode_extend():
    """Keep the LG Developer Mode on: it switches itself off 50 h after the last extension, and our
    webOS app goes with it. Only once the app was installed from here (the key is in state/)."""
    import tv
    if not os.path.exists(tv.DEV_KEY):
        return False
    conf = tv.load_conf()
    if conf.get("kind") != "lg" or not tv.reachable(conf.get("ip"), tv.DEV_PORT, timeout=2):
        return False   # TV off: try again next hour
    print("hplayer: Developer Mode session extended:", tv.extend_devmode(conf["ip"])[:200])
    return True


def retention_loop():
    time.sleep(60)
    devmode_at = 0.0
    while True:
        if time.time() - devmode_at > 24 * 3600:
            try:
                if devmode_extend():
                    devmode_at = time.time()
            except Exception as e:
                print("hplayer: Developer Mode extension failed:", e)
        try:
            purge_bin()              # before the episodes: this the viewer has deleted already
        except Exception as e:
            print("hplayer: emptying the bin failed:", e)
        try:
            SERIES.cleanup(load_progress(), retention_protect())
        except Exception as e:   # never let it kill the server
            print("hplayer: retention failed:", e)
        try:
            SERIES.refetch_stale()
            SERIES.prefetch_new(load_progress())
            if recs.load_key(STATE_DIR):
                SERIES.update_next(RECS.next_air)
        except Exception as e:
            print("hplayer: series refresh failed:", e)
        time.sleep(3600)


RECS = recs.Recs(STATE_DIR)


def remember_watched(ids):
    """Before deleting: put what was watched of these titles into the recommendations' history, so a
    deleted film or series is still known as watched (not suggested again, still shapes the taste).
    A whole series counts: all its episodes in the library at this moment."""
    items, prog = library_items(), load_progress()
    by_id = {i["id"]: i for i in items}
    groups = {}
    for iid in ids:
        it = by_id.get(iid)
        if it:
            groups[it.get("series") or ("\0" + it["title"])] = it
    entries = []
    for key, it in groups.items():
        if it.get("series"):
            eps = [i for i in items if i.get("series") == it["series"]]
            n, last = 0.0, 0
            for e in eps:
                p = prog.get(e["id"]) or {}
                if p.get("duration"):
                    n += 1.0 if series.is_watched(p) else min(1.0, (p.get("position") or 0) / p["duration"])
                    last = max(last, p.get("updated") or 0)
            if n >= 0.2:
                entries.append({"title": it["series"], "year": it.get("year"), "media": "tv",
                                "episodes": int(round(n)) or 1, "at": last})
        else:
            p = prog.get(it["id"]) or {}
            if p.get("duration") and (series.is_watched(p) or (p.get("position") or 0) >= 0.5 * p["duration"]):
                entries.append({"title": it["title"], "year": it.get("year"), "media": "movie",
                                "episodes": None, "at": p.get("updated") or time.time()})
    if entries:
        RECS.remember(entries)
        print("hplayer: kept as watched for recommendations: %s" % ", ".join(e["title"] for e in entries))


def recs_status(force=False):
    """The cached row; recomputed in the background when a day old (or forced) and a key is set."""
    if (force or RECS.stale()) and recs.load_key(STATE_DIR):
        RECS.refresh_async(library_items(), load_progress(), series.is_watched)
    return RECS.status()


GRABS = grab.Grabber(GRAB_DIR, INPUTS)
CREDITS = endcredits.Marks(STATE_DIR)
GRABS.on_done = CREDITS.wake.set
GRABS.cookie_for = site_cookie
SERIES = series.Series(os.path.join(os.path.dirname(GRAB_DIR), "series.json"), INPUTS, GRABS)

AWAKE = Awake(lambda: any(j["status"] == "downloading" for j in GRABS.list()))


def main():
    os.makedirs(INPUTS, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    GRABS.load()
    SERIES.load()
    threading.Thread(target=retention_loop, daemon=True, name="retention").start()
    threading.Thread(target=tv_button_loop, daemon=True, name="tv-button").start()
    threading.Thread(target=CREDITS.loop, args=(complete_files, credits_found), daemon=True, name="credits").start()
    threading.Thread(target=AWAKE.loop, daemon=True, name="awake").start()
    items = scan_library()
    print("hplayer: %d video(s) in %s" % (len(items), INPUTS))
    for i in items:
        flags = []
        if i["faststart"] is False:
            flags.append("moov at end -> slow start/seek, see README")
        if i["meta_error"]:
            flags.append("bad JSON: " + i["meta_error"])
        label = (i["series"] + " S%02dE%02d " % (i["season"] or 0, i["episode"] or 0)) if i["series"] else ""
        print("  - %s%s%s" % (label, i["title"], ("   [!] " + "; ".join(flags)) if flags else ""))
    httpd = Server(("0.0.0.0", PORT), Handler)
    print()
    for ip in local_ips():
        print("TV:     http://%s:%d" % (ip, PORT))
    print("Admin:  http://localhost:%d/admin" % PORT)
    print("Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
