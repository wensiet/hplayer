"""Video sources: reading a player's playlist (seasons / episodes / voice-overs) and getting fresh
video links for it, so series can be added whole and downloaded lazily.

The public repository ships NO source. Code that knows a particular player or site lives in local
modules that stay out of git: every *.py in local_sources/ (next to this file) and in the folders
listed in HPLAYER_SOURCES (os.pathsep-separated). Without one, hplayer still plays local files and
downloads direct MP4 links the browser extension hands over; only "add a whole series" needs a source.

A source module provides (see docs/sources.md):

    claims(url) -> bool                       is this link one of its players?
    fetch(embed, page=None, cookie=None)      {"kind": "series", "seasons": [{"season", "title",
                                                "episodes": [{"episode", "title", "voices": [{"title", "data"}]}]}]}
                                              or {"kind": "film", "voices": [...]}
    mp4_url(embed, data, quality, size_of, cookie=None) -> (url, quality)   a fresh MP4 link for one item
    resolve(embed, data) -> str               optional: the directory that holds <quality>.mp4 files
    subtitles(embed, data, cookie=None) -> [{"title", "url"}]   optional: the subtitle files of one item
    video_prefix(url) -> str | None           optional: the part of a link that survives a token refresh
    HINTS = {...}                             optional: what the browser extension should look for
    search(query, year=None, media=None, cookie_for=None, browser=None) -> [{"title", "year", "page", "poster",
                                                "kind", "info", "label"}]   optional: the TV's "Find on sites"
    player(page, cookie=None, browser=None) -> str   optional: the player link of a page search() found
    (browser(url) -> {"html", "frames", "url"}: the page as Chrome on the Mac got it, for a site that lets
    only a real browser in)

A module may instead (or also) keep the viewer's ratings somewhere; it is used only when its file name is in
HPLAYER_RATE_WITH (comma-separated), because it writes to the viewer's account:

    rate(film, browser) -> dict               film: {"tmdb", "rating": 1-10 or None, "watched": "YYYY-MM-DD" or None, "review": text or None};
                                              raises when it was not saved

Only the Python standard library is used.
"""

import difflib
import glob
import importlib.util
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
_sources = None
_raters = {}      # module name -> module with rate()


def _dirs():
    extra = [d for d in os.environ.get("HPLAYER_SOURCES", "").split(os.pathsep) if d]
    return [os.path.join(ROOT, "local_sources")] + extra


def sources():
    """The loaded source modules (loaded once, on first use)."""
    global _sources
    if _sources is None:
        _sources = []
        for d in _dirs():
            for path in sorted(glob.glob(os.path.join(d, "*.py"))):
                if os.path.basename(path).startswith(("test_", "_")):
                    continue
                name = "hplayer_source_" + os.path.splitext(os.path.basename(path))[0]
                try:
                    spec = importlib.util.spec_from_file_location(name, path)
                    if spec is None or spec.loader is None:
                        continue
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[name] = mod
                    spec.loader.exec_module(mod)
                except Exception as e:      # a broken local module must not take the server down
                    print("hplayer: source %s not loaded: %s" % (path, e))
                    continue
                if callable(getattr(mod, "rate", None)):
                    _raters[name[len("hplayer_source_"):]] = mod
                if callable(getattr(mod, "claims", None)) and callable(getattr(mod, "fetch", None)):
                    _sources.append(mod)
        if _sources:
            print("hplayer: sources: %s" % ", ".join(m.__name__[len("hplayer_source_"):] for m in _sources))
    return _sources


def _find(url):
    return next((m for m in sources() if m.claims(url or "")), None)


def _need(url):
    m = _find(url)
    if not m:
        raise ValueError("no source module knows this player (see docs/sources.md)")
    return m


def is_embed(url):
    """A player link some source can read."""
    return _find(url) is not None


def video_prefix(url):
    """The part of a player link that names the video and survives a token refresh, or None."""
    m = _find(url)
    f = getattr(m, "video_prefix", None) if m else None
    return f(url) if f else None


def fetch(embed, page=None, cookie=None):
    return _need(embed).fetch(embed, page, cookie)


def mp4_url(embed, data, quality, size_of, cookie=None):
    return _need(embed).mp4_url(embed, data, quality, size_of, cookie)


def resolve(embed, data):
    m = _need(embed)
    if not callable(getattr(m, "resolve", None)):
        raise NotImplementedError("this source has no quality directory")
    return m.resolve(embed, data)   # a source may raise NotImplementedError for some of its links


def subtitles(embed, data, cookie=None):
    """[{"title": language, "url": .vtt or .srt}] of one item; [] when the source knows none."""
    f = getattr(_need(embed), "subtitles", None)
    return f(embed, data, cookie) if callable(f) else []


def hints():
    """What the browser extension should look for, from every source: a list of HINTS dicts."""
    return [dict(getattr(m, "HINTS", None) or {}) for m in sources() if getattr(m, "HINTS", None)]


def searchers():
    """The sources that can search their site (the TV's "Find on sites")."""
    return [m for m in sources() if callable(getattr(m, "search", None))]


def search(query, year=None, media=None, cookie_for=None, browser=None):
    """[(module, result)] from every source that can search; one that fails is skipped (logged).
    A page two sources found (mirrors, overlapping modules) is listed once, from the first of them."""
    out, pages = [], set()
    for m in searchers():
        try:
            for r in m.search(query, year, media, cookie_for, browser) or []:
                if isinstance(r, dict) and r.get("page") and r.get("title") and r["page"] not in pages:
                    pages.add(r["page"])
                    out.append((m, r))
        except Exception as e:   # a site down or changed must not break the others
            print("hplayer: search in %s failed: %s" % (m.__name__, e))
    return out


def _norm(title):
    title = re.sub(r"\s*\(\d{4}\)?\s*$", "", str(title or ""))   # some sites write the year into the title
    return re.sub(r"[\W_]+", " ", title.lower().replace("ё", "е")).strip()


def rank(found, titles, year=None, media=None):
    """search() results of all sites as one list, best match first, whichever site it came from.
    titles: the title looked for and its original one. The title itself comes first (the right year, then the
    right kind), then the closest titles; the same film from two sites ends up side by side."""
    wanted = [t for t in map(_norm, titles) if t]
    kind = {"tv": "series", "movie": "film"}.get(media)

    def key(hit):
        r = hit[1]
        names = [n for n in map(_norm, [r["title"]] + str(r["title"]).split(" / ")) if n]
        # the closest of its names (sites write "Title / Original title"), and how close it is
        score, name = max(((difflib.SequenceMatcher(None, w, n).ratio() + (n + " ").startswith(w + " "), n)
                           for w in wanted for n in names), default=(0, ""))
        try:
            off = min(abs(int(r["year"]) - int(year)), 5) if year else 0
        except (KeyError, TypeError, ValueError):
            off = 2                     # no year given: a middling miss, not the worst one
        other = bool(kind and r.get("kind") != kind)
        if name in wanted:
            return (0, off, other, 0, "")
        return (1, -round(score, 3), name, off, other)
    return sorted(found, key=key)       # stable: equal matches keep the order of the sources


def raters():
    """The modules the viewer lets write ratings to an account of theirs: {name: module}."""
    sources()
    on = [n.strip() for n in os.environ.get("HPLAYER_RATE_WITH", "").split(",")]
    return {n: m for n, m in _raters.items() if n in on}


def rate(film, browser):
    """Send one film's rating (and the day it was watched) to every account: {name: what it saved}."""
    return {n: m.rate(film, browser) for n, m in raters().items()}


def player(module, page, cookie=None, browser=None):
    """The player link for a page that module's search() found: the page itself unless it says otherwise."""
    f = getattr(module, "player", None)
    return f(page, cookie, browser) if callable(f) else page
