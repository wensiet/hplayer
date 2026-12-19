"""Read a site player's playlist (seasons / episodes / voice-overs) and get fresh video links for it.

Works with Playerjs-based embed players of this shape:

    https://<player host>/embed/<vid>/<signed token>   the player page (an iframe on the site)
      ...({..., "file": "#2<obfuscated playlist>"})
    POST https://<player host>/api/playlist/load  body: the item's "data" (a JSON string)
      -> {"file": "https://<cdn>/.../<token>/hls.m3u8", ...}

The HLS is cut on the fly from MP4 files next to it: ".../hls.m3u8" -> ".../1080.mp4" etc.
Because the link is fetched again from the item's "data", an expired CDN token is not a problem:
the downloader asks for a fresh one (see grab.py). Only the Python standard library is used.
"""

import base64
import json
import re
import urllib.request
from urllib.parse import urlparse

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
EMBED_RE = re.compile(r"^(https?://[^/]+/embed/\d+/)", re.I)
LOAD_PATH = "/api/playlist/load"


def is_embed(url):
    return bool(EMBED_RE.match(url or ""))


def video_prefix(url):
    """The part of a player link that names the video and survives a token refresh, or None."""
    m = EMBED_RE.match(url or "")
    return m.group(1) if m else None


def _get(url, referer=None, data=None):
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    if data is not None:
        o = urlparse(url)
        headers["Content-Type"] = "application/json"
        headers["Origin"] = "%s://%s" % (o.scheme, o.netloc)
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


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


def fetch(embed, page=None):
    """The playlist of a player page, normalised:
    {"kind": "series", "seasons": [{"season": 1, "episodes": [{"episode": 1, "title": .., "voices": [{"title", "data"}]}]}]}
    {"kind": "film", "voices": [{"title", "data"}]}"""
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


def mp4_url(embed, data, quality, size_of):
    """Fresh MP4 link at the wanted quality, or the best one below it. size_of(url) -> bytes or None."""
    base = resolve(embed, data)
    for q in [q for q in (2160, 1440, 1080, 720, 480, 360) if q <= quality] or [360]:
        u = "%s/%d.mp4" % (base, q)
        if size_of(u):
            return u, q
    raise ValueError("no MP4 on the CDN for this episode")
