"""Read a site player's playlist (seasons / episodes / voice-overs) and get fresh video links for it.

Works with Playerjs-based embed players of this shape:

    https://<player host>/embed/<vid>/<signed token>   the player page (an iframe on the site)
      ...({..., "file": "#2<obfuscated playlist>"})
    POST https://<player host>/api/playlist/load  body: the item's "data" (a JSON string)
      -> {"file": "https://<cdn>/.../<token>/hls.m3u8", ...}

The HLS is cut on the fly from MP4 files next to it: ".../hls.m3u8" -> ".../1080.mp4" etc.
Because the link is fetched again from the item's "data", an expired CDN token is not a problem:
the downloader asks for a fresh one (see grab.py). Only the Python standard library is used.

A second kind of player lives on the site page itself, no iframe:

    https://<site>/<section>/.../<id>-<slug>.html       the page: initCDNSeriesEvents(<id>, <voice id>, ...)
    POST https://<site>/ajax/get_cdn_series/  form: id, translator_id, action=get_episodes
      -> {"episodes": "<li data-season_id=.. data-episode_id=..>"}
    POST the same with season, episode, action=get_stream
      -> {"url": "[720p]https://<cdn>/...mp4:hls:manifest.m3u8 or https://<cdn>/...mp4,[1080p]..."}

For it the page URL plays the part of the "embed" link (it does not expire), and an item's "data" is
a dict. The site's cookies (a logged-in account) go with every request to it: they unlock the
qualities of a paid account.
"""

import base64
import gzip
import json
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, urlparse

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
EMBED_RE = re.compile(r"^(https?://[^/]+/embed/\d+/)", re.I)
LOAD_PATH = "/api/playlist/load"
PAGE_RE = re.compile(r"^https?://[^/?#]+/(?:[^/?#]+/)*\d+-[^/?#]+\.html$", re.I)
AJAX_PATH = "/ajax/get_cdn_series/"
AD_CLIP = 30 << 20   # without a paid account its qualities are an ad clip of a few MB


def is_embed(url):
    return bool(EMBED_RE.match(url or "") or PAGE_RE.match(url or ""))


def video_prefix(url):
    """The part of a player link that names the video and survives a token refresh, or None.
    None for a site page player too: its link never expires, so there is nothing to refresh."""
    m = EMBED_RE.match(url or "")
    return m.group(1) if m else None


def _get(url, referer=None, data=None, cookie=None):
    """data: bytes go as JSON, a dict as a form (the way a page's own script posts)."""
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    if cookie:
        headers["Cookie"] = cookie
    if data is not None:
        o = urlparse(url)
        headers["Origin"] = "%s://%s" % (o.scheme, o.netloc)
        if isinstance(data, dict):
            data = urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            headers["X-Requested-With"] = "XMLHttpRequest"
        else:
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        b = r.read()
    if b[:2] == b"\x1f\x8b":   # some sites gzip whether asked to or not
        b = gzip.decompress(b)
    return b.decode("utf-8", "replace")


def decode_file(s):
    """Playerjs '#2' playlist: '#2' + two digits (a separator char code) + pieces; long pieces carry
    junk around the real base64 (the last digit says how much), the joined base64 is the JSON."""
    if not s.startswith("#2"):
        raise ValueError("unknown playlist format")
    s = s[2:]
    sep, body = chr(int(s[:2])), s[2:]
    out = []
    for t in body.split(sep):
        e = int(t[-1]) if t and t[-1].isdigit() else 0
        out.append(t[2 * e:len(t) - e - 1] + t[:e] if len(t) > 32 else t)
    b = "".join(out)
    b += "=" * (-len(b) % 4)
    return json.loads(base64.b64decode(b).decode("utf-8"))


def _clean(title):
    title = re.sub(r"<[^>]+>", "", title or "")
    return re.sub(r"\s+", " ", title.replace("\xa0", " ")).strip()


def _num(s_id, letter):
    m = re.search(letter + r"(\d+)", s_id or "", re.I)
    return int(m.group(1)) if m else None


def fetch(embed, page=None, cookie=None):
    """The playlist of a player page, normalised:
    {"kind": "series", "seasons": [{"season": 1, "episodes": [{"episode": 1, "title": .., "voices": [{"title", "data"}]}]}]}
    {"kind": "film", "voices": [{"title", "data"}]}"""
    if PAGE_RE.match(embed or ""):
        return _page_fetch(embed, cookie)
    if not is_embed(embed):
        raise ValueError("this is not a player page")
    html = _get(embed, referer=page)
    m = re.search(r'"file"\s*:\s*"(#2[^"]+)"', html)
    if not m:
        raise ValueError("no playlist in the player (page expired? open the film again)")
    tree = decode_file(m.group(1))
    if isinstance(tree, dict):
        tree = [tree]

    def voices(items):
        return [{"title": _clean(v.get("title")), "data": v["data"]} for v in items if v.get("data")]

    if tree and tree[0].get("folder") and tree[0]["folder"][0].get("folder"):   # season > episode > voice
        seasons = []
        for s in tree:
            eps = []
            for e in s.get("folder") or []:
                eps.append({"episode": _num(e.get("id"), "e") or len(eps) + 1, "title": _clean(e.get("title")),
                            "voices": voices(e.get("folder") or [])})
            seasons.append({"season": _num(s.get("id"), "s") or len(seasons) + 1, "title": _clean(s.get("title")),
                            "episodes": eps})
        return {"kind": "series", "seasons": seasons}
    flat = []
    for it in tree:   # a film: voices, maybe grouped one level deeper
        flat += voices(it.get("folder") or []) if it.get("folder") else voices([it])
    return {"kind": "film", "voices": flat}


def resolve(embed, data):
    """Fresh link for one playlist item: the directory that holds <quality>.mp4 files."""
    o = urlparse(embed)
    body = json.dumps(data).encode()
    r = json.loads(_get("%s://%s%s" % (o.scheme, o.netloc, LOAD_PATH), referer=embed, data=body))
    f = r.get("file") or ""
    if not f.startswith("http"):
        raise ValueError("the player gave no link")
    return f.rsplit("/", 1)[0]


def mp4_url(embed, data, quality, size_of, cookie=None):
    """Fresh MP4 link at the wanted quality, or the best one below it. size_of(url) -> bytes or None."""
    if isinstance(data, dict):
        return _page_mp4(embed, data, quality, size_of, cookie)
    base = resolve(embed, data)
    for q in [q for q in (2160, 1440, 1080, 720, 480, 360) if q <= quality] or [360]:
        u = "%s/%d.mp4" % (base, q)
        if size_of(u):
            return u, q
    raise ValueError("no MP4 on the CDN for this episode")


# ---------------------------------------------------------------- a player on the site page itself

def _ajax(page, form, cookie):
    o = urlparse(page)
    url = "%s://%s%s?t=%d" % (o.scheme, o.netloc, AJAX_PATH, time.time() * 1000)
    r = json.loads(_get(url, referer=page, data=form, cookie=cookie))
    if not r.get("success"):
        raise ValueError(_clean(r.get("message")) or "the player refused")
    return r


def _page_fetch(page, cookie):
    html = _get(page, cookie=cookie)
    m = re.search(r"initCDNSeriesEvents\(\s*(\d+)\s*,\s*(\d+)", html)
    if not m:   # ponytail: a film from this player is grabbed as one file, from the popup
        return {"kind": "film", "voices": []}
    vid, default = m.groups()
    voices = [(t, _clean(n)) for t, n in
              re.findall(r'<li[^>]*?data-translator_id="(\d+)"[^>]*>(.*?)</li>', html, re.S)] or [(default, "Default")]

    def episodes(tid):   # voices can have different episodes: each one is asked for its own list
        try:
            r = _ajax(page, {"id": vid, "translator_id": tid, "action": "get_episodes"}, cookie)
        except (OSError, ValueError):
            return []    # e.g. a voice for paid accounts only
        return re.findall(r'data-season_id="(\d+)"\s+data-episode_id="(\d+)"[^>]*>([^<]*)', r.get("episodes") or "")

    with ThreadPoolExecutor(6) as ex:
        lists = list(ex.map(episodes, [t for t, _n in voices]))
    seasons = {}
    for (tid, title), eps in zip(voices, lists):
        for s, e, t in eps:
            ep = seasons.setdefault(int(s), {}).setdefault(int(e), {"episode": int(e), "title": _clean(t), "voices": []})
            ep["voices"].append({"title": title, "data": {"id": vid, "translator_id": tid, "season": s, "episode": e}})
    if not seasons:
        raise ValueError("the player lists no episodes")
    return {"kind": "series", "seasons": [{"season": s, "title": "Season %d" % s, "episodes": [eps[e] for e in sorted(eps)]}
                                          for s, eps in sorted(seasons.items())]}


def parse_streams(s):
    """'[720p]<hls> or <mp4>,[1080p Ultra]...' -> [(quality, paid, mp4 url)]."""
    if s.startswith("#"):
        raise ValueError("the player's links are scrambled (not supported yet)")
    out = []
    for label, links in re.findall(r"\[([^\]]*)\]([^,\[]+)", s):
        name = _clean(label)
        m = re.search(r"(\d{3,4})p|([24])K", name, re.I)
        if not m:
            continue
        q = int(m.group(1)) if m.group(1) else {"2": 1440, "4": 2160}[m.group(2)]
        mp4 = next((u for u in links.split(" or ") if ":hls:" not in u), links.split(" or ")[0].split(":hls:")[0]).strip()
        out.append((q, "prem" in label or "ultra" in name.lower(), mp4))
    return out


def _page_mp4(page, data, quality, size_of, cookie):
    r = _ajax(page, dict(data, action="get_stream"), cookie)
    found = sorted(parse_streams(r.get("url") or ""), reverse=True)   # best first, the paid one before the free one
    for q, paid, u in [f for f in found if f[0] <= quality] or found[-1:]:
        n = size_of(u)
        if n and not (paid and n < AD_CLIP):
            return u, q
    raise ValueError("no MP4 on the CDN for this episode")
