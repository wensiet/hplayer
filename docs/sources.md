# Video sources

hplayer plays files from `inputs/` and downloads direct video links the browser extension hands over. Everything that depends on a particular player or site, such as listing a series' episodes and voice-overs or getting a fresh link to an episode, lives in **source modules that are not part of this repository**.

## Why they are not in the repository

- Code that knows one site's player is the part that can turn distributing the repository into a legal problem (it can be read as a tool aimed at that service), and nobody else can use it anyway.
- hplayer is a home player. Which services you use it with, and whether you are entitled to that content, is your responsibility; see the disclaimer in the README.

## Where they live

`playlist.py` loads every `*.py` in `local_sources/` (git-ignored) and in the folders listed in `HPLAYER_SOURCES` (separated by `:`). Files starting with `test_` or `_` are skipped. A module that fails to import is logged and skipped; the server keeps running.

## Keeping them in your own private repository

Clone a private repository of your own straight into the folder: `git clone <your private repo> local_sources`. `local_sources/` is git-ignored here, so its own `.git` works inside it (`git -C local_sources pull`). Not a submodule, on purpose: a submodule writes the private repository's address into this public one.

## The interface

```python
def claims(url) -> bool: ...
    # Is this link (a player iframe or a page) one of yours?

def fetch(embed, page=None, cookie=None) -> dict: ...
    # The playlist, normalised:
    # {"kind": "series", "seasons": [{"season": 1, "title": "...", "episodes": [
    #     {"episode": 1, "title": "...", "voices": [{"title": "...", "data": <anything JSON>}]}]}]}
    # or {"kind": "film", "voices": [...]}
    # If a voice needs a request of its own, retry it: a voice left out here looks removed.

def mp4_url(embed, data, quality, size_of, cookie=None) -> tuple: ...
    # A fresh MP4 link for one item ("data" from fetch) at `quality` or the best one below it:
    # (url, quality). size_of(url) returns the file size or None; use it to check a link works.

def resolve(embed, data) -> str: ...          # optional
    # The directory that holds <quality>.mp4 files: lets a slow download switch to a fresh link
    # of the same quality (grab.py). Raise NotImplementedError for a link that has no such
    # directory: hplayer then looks for the same file name among the links mp4_url gives.

def subtitles(embed, data, cookie=None) -> list: ...   # optional
    # The subtitle files the player has for one item: [{"title": "English", "url": ".vtt or .srt"}].
    # hplayer keeps every one of them next to the video.

def video_prefix(url) -> str | None: ...      # optional
    # The part of a player link that names the video and survives a token refresh. When a player
    # link expires, hplayer reopens the page in the browser and matches the new link by this prefix.

def search(query, year=None, media=None, cookie_for=None, browser=None) -> list: ...   # optional: the TV's "Find on sites"
    # The site's own search for a title the viewer picked on the TV (media: "movie" or "tv", a hint):
    # [{"title", "year", "page", "poster", "kind": "series" | "film", "info": "a line to tell them apart",
    #   "label": "what the TV calls this site"}], best match first (hplayer then
    # ranks the matches of all sites together by title; this order only breaks ties). cookie_for(url) gives the
    # cookies the extension last sent for that site (None if it never did). `page` must be a link the server can turn
    # into a player: claimed by claims(), or by player() below.
    # browser(url) -> {"html", "frames", "url"}: the page as Chrome on the Mac got it (a background tab the
    # extension reads and closes). For a site that lets only a real browser in; a few seconds per call.

def player(page, cookie=None, browser=None) -> str: ...   # optional
    # The player link for a page search() found, when the page is not a player itself.

def rate(film, browser) -> dict: ...          # optional: keep the viewer's rating in an account of theirs
    # film: {"tmdb", "rating": 1-10 or None, "watched": "YYYY-MM-DD" or None (a diary entry), "review": text or None}.
    # Returns what was saved; raises ValueError / OSError when it was not. Used only when the module's file name is
    # in HPLAYER_RATE_WITH (state/env): it writes to an account, and a shared module must not do that for everybody.
    # A module may have only this, without claims() and fetch().
    # browser(url, steps=gen): gen(page) yields {"url", "method", "headers", "body"} for the page to request from its
    # own site, with the viewer's session, and gets {"status", "text"} back; its return value is what browser() returns.

HINTS = {                                     # optional: what the browser extension looks for
    "frame": [r"regex"],          # iframes that are players
    "capture": [r"regex"],        # a POST whose JSON body is the item being played
    "page": [r"regex"],           # pages that are players themselves
    "series_marker": "css",       # on such a page: a selector that is there when it lists episodes
    "voice": "css",               # the selected voice-over's element
    "cookies": False,             # send the page's cookies with this source's requests
}
```

The extension gets the hints from `GET /api/sources` (from the Mac only) and knows no site by itself.

## Requests

Open every link a site's page or API gave you with `grab.public_open(request, timeout)` (`import grab` inside the function), not with `urllib.request.urlopen`: it is the same call, but it refuses addresses on this Mac and in the home network, redirects included. The video link itself is checked by the downloader.

## Tests

Tests for a source module live next to it (`local_sources/test_*.py`). The registry itself is tested in `test_hplayer.py` with a fake source.
