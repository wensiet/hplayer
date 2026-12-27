"""Recommendations: what to watch next, from what was watched here and TMDB's open catalogue.

How it works (see docs/recommendations.md for the why):

  1. Seeds. Every series / film watched here (library progress) or elsewhere (imported history, see
     parse_history) gets a weight: engagement (log of episodes watched, or completion of a film)
     x recency (0.3 + 0.7 * 0.5^(days/90): fresh counts more, but taste from a year ago still counts).
     Started and abandoned is a negative seed.
  2. Match. Each seed is looked up on TMDB by title (+ year), ru-RU; the match is cached.
  3. Candidates. For every seed: TMDB "recommendations" (people who watched it also watched,
     coef 1.0) and "similar" (genres / keywords, coef 0.5).
  4. Score. sum over seeds of weight x coef / (1 + rank in that seed's list), times a genre-profile
     bonus and a Bayesian quality factor; hidden ("not interested") titles and their look-alikes lose.
  5. Diversity. Re-rank with MMR (good *and* unlike what is already picked), at most 3 per seed.
  6. Cold start. With fewer than 3 seeds, this week's TMDB trending in the viewer's genres fills in.

Recomputed at most once a day in the background; the result is cached in state/recs.json.
Only titles (and years) of what was watched are sent to TMDB. Standard library only.
"""

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import llm

API = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/"
# Content language: TMDB titles/overviews and the LLM's reasons. Not the interface (that is English):
# the library and the imported history are in Russian, and TMDB matches them best in that language.
LANG = os.environ.get("HPLAYER_RECS_LANG", "ru-RU")
HALF_LIFE_DAYS = 90
RECENCY_FLOOR = 0.3      # old taste never fades below this share
REFRESH = 24 * 3600
LIST_TTL = 7 * 24 * 3600 # TMDB neighbour lists change slowly: reuse them for a week
EPISODES_PER_SEASON = 10 # imported history says "season 3 episode 2": roughly 22 episodes watched
ROW = 18                 # recommendations shown (plus the LLM's own titles mixed in)
UNFINISHED = 10          # "finish what you started": series from the history with episodes left
UNFINISHED_MIN = 3       # watched at least this many episodes: fewer is a taste, not a start
PEOPLE_FILMS, PEOPLE_SERIES = 100, 25  # the most-liked films and series whose people make the profile:
                         # apart, as by weight series (growing with every episode) crowd films out; and
                         # nearly all films, since recency pushed a director's older films out (seen live)
PEOPLE_MIN = {"maker": 2, "actor": 3}  # distinct titles (a franchise counts once) a person must be behind
PEOPLE_TOP = 10          # favourite people whose other works become candidates
PEOPLE_COEF = 0.6        # their works weigh less than "watched together" lists
MAKER_JOBS = ("Director", "Creator")
SHORTLIST = 120          # candidates handed to the LLM (llm.py) to pick the row and the themed rows from
ROWS = 10                # themed rows the LLM groups the candidates into ("Crime with dark humour")
EXTRAS = 12              # titles of its own the LLM may add (each checked on TMDB), mixed into the row
ROW_OWN = 3              # titles of its own the LLM may add to each themed row (checked on TMDB too)
ROW_MAX = 12             # cards in one row of the "For you" screen
ROW_MIN = 5              # a row left with fewer (after the checks and the repeats) is dropped
ALL_ROWS = 18            # rows on the "For you" screen at most, the LLM's and the engine's together
APPEARS = 2              # one title in at most this many rows
BECAUSE_ROWS = 3         # "Because you watched X": for the most recent of the most liked titles
PEOPLE_ROWS = 3          # "More from <favourite person>"
GEM_RATING, GEM_VOTES = 7.3, (50, 1500)   # "Hidden gems": rated high by few
FRESH_YEARS = 1          # "New for you": released this year or the year before
FRESH_TTL = 24 * 3600    # TMDB "discover" of new titles in the favourite genres: once a day
LOOKUP_TTL = 30 * 24 * 3600   # the LLM's own titles looked up on TMDB: remembered for a month
PER_SEED = 3             # at least this many allowed per seed; more for a seed with a bigger share of interest
COEF = {"recommendations": 1.0, "similar": 0.5}
# TMDB "similar" (keyword overlap) is mostly noise in practice (Terminator -> Pokemon 2000), so it is
# only a fallback for titles with no "recommendations" (co-watching) at all.
QUALITY_M, QUALITY_C = 200, 6.5   # Bayesian rating: votes needed to trust it, prior mean
MIN_RATING, MIN_RATING_VOTES = 6.5, 200   # viewers clearly did not like it: never suggest
RATING_NEUTRAL = 5.5     # the viewer's own rating (1-10) of an imported title: above is a like, below a dislike
# What the viewer does on the TV, learned without asking (Recs.signal, see docs/recommendations.md):
SHOWN_FREE = 3           # days a title may be on the screen, never opened, before it starts to sink
SHOWN_DECAY, SHOWN_FLOOR = 0.85, 0.4   # x0.85 for every further day, down to 40%
BACK_DECAY, BACK_FLOOR = 0.85, 0.6     # opened and left with Back: x0.85 each time, down to 60%
FIND_BOOST = 1.2         # looked for on the sites, not added (yet): kept up in the row
WANT_WEIGHT = {"find": 0.4, "add": 0.8}
LATER_WEIGHT = 0.6       # saved for later on the TV: a positive seed (wanted, not watched yet)   # a positive seed: looked for it / added it to the library
LIKE_N = 15              # "More like this": titles the LLM is asked for (each checked on TMDB)
LIKE_Q_TTL = 30 * 24 * 3600   # its questions for a title are remembered for a month: the same title, the same questions
ASKED_KEEP = 10          # the last answers ("what hooked you in Fargo") kept for the taste profile
SIGNAL_TTL = 60 * 86400  # a title untouched this long forgets its signals (shown again later: a fresh start)
BINGE_MAX = 1.4          # a series watched 3+ episodes a day counts up to 40% more than one a week
BINGE_MIN_EPISODES = 3
FILM_DROPPED = (0.2, 0.5, 7)   # a film stopped between 20% and 50% and not back for a week: dropped
DROPPED_FILM_WEIGHT = -0.3
REWATCH_BONUS, REWATCH_MAX = 0.3, 2   # +30% for each time watched again, at most twice


KEY_RE = re.compile(r"^(movie|tv):\d+$")


class NoKey(Exception):
    pass


def load_key(state_dir):
    """TMDB key: env TMDB_API_KEY or state/tmdb_key.txt. A v4 read token (eyJ...) or a v3 api key."""
    k = os.environ.get("TMDB_API_KEY", "").strip()
    if not k:
        try:
            with open(os.path.join(state_dir, "tmdb_key.txt"), encoding="utf-8") as f:
                k = f.read().strip()
        except OSError:
            k = ""
    return k or None


class TMDB:
    def __init__(self, key):
        if not key:
            raise NoKey("no TMDB key")
        self.key = key
        self.calls = 0

    def get(self, path, **params):
        params.setdefault("language", LANG)
        headers = {"Accept": "application/json"}
        if self.key.startswith("eyJ"):
            headers["Authorization"] = "Bearer " + self.key
        else:
            params["api_key"] = self.key
        url = API + path + "?" + urllib.parse.urlencode(params)
        self.calls += 1
        for attempt in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise NoKey("TMDB rejected the key")
                if e.code == 429 and attempt < 2:      # rate limited: back off a little
                    time.sleep(2 + attempt * 3)
                    continue
                raise
        return {}


# ------------------------------------------------------------------ seeds

def _norm(s):
    return re.sub(r"[^\w]+", " ", (s or "").lower().replace("ё", "е")).strip()


def recency(days):
    return RECENCY_FLOOR + (1 - RECENCY_FLOOR) * 0.5 ** (max(0.0, days) / HALF_LIFE_DAYS)


HIST_LINE = re.compile(r"^(вчера|сегодня|\d{2}-\d{2}-\d{4})\s+(.+?)\s+\((\d{4})([^)]*)\)\s*(.*)$", re.I)
HIST_EP = re.compile(r"(\d+)\s+сезон\s+(\d+)(?:-(\d+))?\s+серия", re.I)


def parse_history(text, now=None):
    """Watch history copied from a site's "history" page, one title per line:
        18-12-2026    Сериал Лямбда (2018-2023, проект завершен)    1 сезон 4 серия (Субтитры)
        вчера    Сериал Альфа (2013 - ...)    8 сезон 6 серия (Studio)
        07-12-2026    Фильм Бета (2012)    Дубляж
    Other lines (headers, "смотреть ещё 4 серии") are skipped. Alternative titles after " / " are
    dropped. Returns [{title, year, media, season, episode, at}]."""
    now = now or time.time()
    out = []
    for line in (text or "").splitlines():
        m = HIST_LINE.match(line.strip())
        if not m:
            continue
        when, title, year, years_rest, info = m.groups()
        if when.lower() == "вчера":
            at = now - 86400
        elif when.lower() == "сегодня":
            at = now
        else:
            at = time.mktime(time.strptime(when, "%d-%m-%Y")) + 12 * 3600
        ep = HIST_EP.search(info)
        media = "tv" if ep or "-" in years_rest or "проект завершен" in years_rest else "movie"
        out.append({"title": title.split(" / ")[0].strip(), "year": int(year), "media": media,
                    "season": int(ep.group(1)) if ep else None,
                    "episode": int(ep.group(3) or ep.group(2)) if ep else None, "at": at})
    return out


def parse_import(text):
    """What `import` accepts: a watch history page copied from a site (parse_history), or a JSON list
    made by your own converter from wherever the viewer kept a record:
        [{"title": "Fight Club", "year": 1999, "media": "movie", "rating": 9, "date": "2024-11-01",
          "original": null}, ...]
    Only "title" is required. media: "movie" (default) or "tv". rating: the viewer's own, 1-10.
    original: the title's original name, tried on TMDB when "title" finds nothing."""
    if not (text or "").lstrip().startswith("["):
        return parse_history(text)
    out = []
    for e in json.loads(text):
        if not isinstance(e, dict) or not e.get("title"):
            continue
        try:
            at = time.mktime(time.strptime(str(e.get("date") or ""), "%Y-%m-%d")) + 12 * 3600
        except ValueError:
            at = time.time()
        try:
            rating = float(e["rating"]) if 1 <= float(e["rating"]) <= 10 else None
        except (KeyError, TypeError, ValueError):
            rating = None
        out.append({"title": str(e["title"]).strip(), "year": int(e["year"]) if str(e.get("year") or "").isdigit() else None,
                    "media": "tv" if e.get("media") == "tv" else "movie", "season": e.get("season"),
                    "episode": e.get("episode"), "original": e.get("original") or None, "rating": rating, "at": at})
    return out


def rating_weight(rating):
    """Weight of a title by the viewer's own 1-10 rating: 10 -> 1, RATING_NEUTRAL -> 0, 1 -> -0.5.
    A dislike counts half: it says less about taste than a like does."""
    r = float(rating)
    span = 10 - RATING_NEUTRAL if r >= RATING_NEUTRAL else 2 * (RATING_NEUTRAL - 1)
    return (r - RATING_NEUTRAL) / span


def merge_same(seeds):
    """One seed per TMDB title. The same film arrives under two names when it was rated on two sites
    (or imported and also watched here), and must not count twice. A rating the viewer gave beats a
    signal guessed from watching; between two of a kind the stronger opinion stays."""
    def ident(s):
        return (s["match"]["media"], s["match"]["id"]) if s.get("match") else s["key"]

    def rank(s):
        return bool(s.get("rated")), abs(s["weight"])
    best = {}
    for s in seeds:
        if ident(s) not in best or rank(s) > rank(best[ident(s)]):
            best[ident(s)] = s
    return [s for s in seeds if best[ident(s)] is s]


def binge(done_at):
    """How eagerly a series was watched: episodes finished per day over the days it was watched.
    One a week or slower: x1; 3 a day or more: x BINGE_MAX. Eight episodes in a weekend say more
    about taste than eight over half a year."""
    if len(done_at) < BINGE_MIN_EPISODES:
        return 1.0
    rate = len(done_at) / ((max(done_at) - min(done_at)) / 86400.0 + 1)
    return 1 + (BINGE_MAX - 1) * min(1.0, max(0.0, rate - 0.5) / 2.5)


def seeds_from(items, progress, now=None, is_watched=None, history=None):
    """[{key, title, year, media, weight, last}] from library items with progress, plus imported history."""
    now = now or time.time()
    groups = {}
    for it in items:
        if it.get("series"):
            key, title, media = "tv:" + _norm(it["series"]), it["series"], "tv"
        else:
            key, title, media = "movie:" + _norm(it.get("title")), it.get("title"), "movie"
        g = groups.setdefault(key, {"key": key, "title": title, "year": it.get("year"), "media": media,
                                    "episodes": 0, "watched": 0.0, "last": 0, "started": False,
                                    "done_at": [], "views": 0})
        g["episodes"] += 1
        p = progress.get(it["id"]) or {}
        if not p.get("duration"):
            continue
        g["started"] = True
        g["last"] = max(g["last"], p.get("updated") or 0)
        g["views"] = max(g["views"], p.get("views") or 0)   # watched again after the end (server.save_progress)
        done = (is_watched(p) if is_watched else p.get("position", 0) >= 0.9 * p["duration"]) or bool(p.get("views"))
        g["watched"] += 1.0 if done else min(1.0, (p.get("position") or 0) / p["duration"])
        if done and p.get("updated"):
            g["done_at"].append(p["updated"])
    out = []
    for g in groups.values():
        if not g["started"]:
            continue
        days = (now - g["last"]) / 86400.0
        decay = recency(days)
        lo, hi, wait = FILM_DROPPED
        if g["watched"] < 0.2 and days > 3:            # started, dropped, never came back
            weight = -0.5 * decay
        elif g["media"] == "movie" and lo <= g["watched"] < hi and days > wait:   # gave up on the film
            weight = DROPPED_FILM_WEIGHT * decay
        elif g["media"] == "tv":
            weight = math.log2(1 + g["watched"]) * decay * binge(g["done_at"])
        else:
            weight = (0.3 + 0.7 * min(1.0, g["watched"])) * decay
        if weight > 0 and g["views"]:
            weight *= 1 + REWATCH_BONUS * min(REWATCH_MAX, g["views"])
        if weight:
            out.append({"key": g["key"], "title": g["title"], "year": g["year"], "media": g["media"],
                        "weight": round(weight, 4), "last": g["last"], "lib": True})
    seen = {s["key"]: s for s in out}
    for h in history or []:
        days = (now - h["at"]) / 86400.0
        if h.get("rating") is not None:   # a stated opinion does not fade, and its date is when it was typed in
            weight = rating_weight(h["rating"])
        elif h["media"] == "tv":
            n = h["episodes"] if h.get("episodes") is not None else \
                (max(1, h.get("season") or 1) - 1) * EPISODES_PER_SEASON + (h.get("episode") or 0)
            weight = -0.3 * recency(days) if n <= 1 and days > 30 else math.log2(1 + n) * recency(days)
        else:
            weight = recency(days)
        key = h["media"] + ":" + _norm(h["title"])
        rated = h.get("rating") is not None
        s = {"key": key, "title": h["title"], "year": h.get("year"), "media": h["media"],
             "weight": round(weight, 4), "last": h["at"], "original": h.get("original"), "rated": rated}
        if h["media"] == "tv" and h.get("season") and h.get("episode") is not None:
            s["pos"] = [h["season"], h["episode"]]     # where the viewer stopped: "finish what you started"
        if rated:
            s["rating"] = h["rating"]
        old = seen.get(key)
        if old is not None and s.get("pos") and not old.get("pos"):
            old["pos"] = s["pos"]
        if old is None:
            seen[key] = s
            out.append(s)
            continue
        if rated != bool(old.get("rated")):       # a rating the viewer gave beats a guess from watching,
            wins = rated                          # even a low one against a film watched to the end
        elif rated:
            wins = abs(weight) > abs(old["weight"])
        else:
            wins = weight > old["weight"]         # watched both here and elsewhere: the stronger signal
        if wins:
            old.update(weight=s["weight"], last=max(old["last"], s["last"]), year=old["year"] or s["year"],
                       rated=rated, original=old.get("original") or s["original"])
    out.sort(key=lambda s: -abs(s["weight"]))
    return out


def marked_seeds(marked, now=None, weight_of=None):
    """Seeds from what the viewer marked "already watched" in the row (Recs.watched). The TMDB id is
    already known, so there is no search; it counts as one title's worth of interest, because for a
    series we only know that it was watched, not how far."""
    now = now or time.time()
    out = []
    for key, w in (marked or {}).items():
        if not w.get("tmdb") or not w.get("title"):
            continue
        weight = recency((now - (w.get("at") or 0)) / 86400.0) * (weight_of(w) if weight_of else 1.0)
        if not weight:
            continue
        media = w.get("media") or "movie"
        out.append({"key": key, "title": w["title"], "year": w.get("year"), "media": media,
                    "weight": round(weight, 4), "last": w.get("at") or 0,
                    "match": {"id": w["tmdb"], "media": media, "title": w["title"],
                              "genres": w.get("genres") or []}})
    return out


# ------------------------------------------------------------------ matching

def match(api, seed, cache):
    """TMDB id for a seed, cached by its key. Prefers the seed's media type and year."""
    if seed["key"] in cache:
        return cache[seed["key"]]
    media = seed["media"]
    params = {"query": seed["title"]}
    if seed.get("year"):
        params["first_air_date_year" if media == "tv" else "year"] = seed["year"]
    res = api.get("/search/" + media, **params).get("results") or []
    if not res and seed.get("year"):
        res = api.get("/search/" + media, query=seed["title"]).get("results") or []
    if not res and seed.get("original"):   # a title typed with "е" for "ё" finds nothing: try its original name
        res = api.get("/search/" + media, query=seed["original"]).get("results") or []
    m = None
    if res:
        want = {_norm(seed["title"]), _norm(seed.get("original") or seed["title"])}
        exact = [r for r in res if want & {_norm(r.get("name") or r.get("title")), _norm(r.get("original_name") or r.get("original_title"))}]
        best = max(exact or res[:3], key=lambda r: r.get("popularity") or 0)
        m = {"id": best["id"], "media": media, "title": best.get("name") or best.get("title"),
             "genres": best.get("genre_ids") or []}
    cache[seed["key"]] = m
    return m


# ------------------------------------------------------------------ scoring

def _year(r):
    d = r.get("first_air_date") or r.get("release_date") or ""
    return int(d[:4]) if d[:4].isdigit() else None


def _quality(r):
    v, R = r.get("vote_count") or 0, r.get("vote_average") or 0
    bayes = (v / (v + QUALITY_M)) * R + (QUALITY_M / (v + QUALITY_M)) * QUALITY_C
    return bayes / QUALITY_C


def _cos(a, b):
    num = sum(a.get(k, 0) * b.get(k, 0) for k in a)
    da = math.sqrt(sum(x * x for x in a.values()))
    db = math.sqrt(sum(x * x for x in b.values()))
    return num / (da * db) if da and db else 0.0


def _jaccard(a, b):
    a, b = set(a), set(b)
    return len(a & b) / len(a | b) if a | b else 0.0


def genre_profile(seeds):
    """{genre id: summed weight of the titles with it} (dropped titles pull a genre down)."""
    profile = {}
    for s in seeds:
        for g in (s.get("match") or {}).get("genres") or []:
            profile[g] = profile.get(g, 0) + s["weight"]
    return profile


def nudges(signals):
    """{candidate key: factor} from what the viewer did with it on the TV (Recs.signal). Shown for days
    and never opened sinks slowly; opened and left with Back sinks a little; looked for on the sites
    stays up. Never a ban: that is what "Not interested" is for."""
    out = {}
    for key, g in (signals or {}).items():
        f = 1.0
        if not g.get("opened"):
            f *= max(SHOWN_FLOOR, SHOWN_DECAY ** max(0, (g.get("shown") or 0) - SHOWN_FREE))
        if g.get("backs"):
            f *= max(BACK_FLOOR, BACK_DECAY ** g["backs"])
        if g.get("find") and not g.get("add"):
            f *= FIND_BOOST
        if f != 1.0:
            out[key] = f
    return out


def signal_counts(signals):
    """For the admin page: how much the TV has taught the engine."""
    return {"tracked": len(signals), "opened": sum(1 for g in signals.values() if g.get("opened")),
            "passed": sum(1 for g in signals.values() if g.get("backs")),
            "sinking": sum(1 for g in signals.values() if not g.get("opened") and (g.get("shown") or 0) > SHOWN_FREE),
            "wanted": sum(1 for g in signals.values() if g.get("find") or g.get("add"))}


def signal_profile(signals, n=15):
    """For the LLM: [(label, [titles])] of what the viewer did on the TV, most recent first."""
    recent = sorted((g for g in signals.values() if g.get("title")), key=lambda g: -(g.get("at") or 0))
    pick = lambda f: [g["title"] for g in recent if f(g)][:n]
    return [(l, t) for l, t in (
        ("Added from the suggestions (wants to watch it)", pick(lambda g: g.get("add"))),
        ("Looked for on the sites", pick(lambda g: g.get("find") and not g.get("add"))),
        ("Opened the title page and passed on it", pick(lambda g: g.get("backs") and not (g.get("find") or g.get("add")))),
        ("Shown for days, never opened", pick(lambda g: not g.get("opened") and (g.get("shown") or 0) > SHOWN_FREE)),
    ) if t]


def like_q_key(item):
    return "%s|%s|%s" % (item["key"], _norm(item.get("title")), item.get("year") or "")


def asked_profile(asked):
    """For the LLM: what the viewer said hooked them, when they pressed "More like this"."""
    return [("Said what hooked them in %s" % a["title"],
             ["%s %s" % (x["q"], ", ".join(x["picked"])) for x in a.get("answers") or []])
            for a in asked if a.get("title") and a.get("answers")]


def want_weight(g):
    """A seed's weight (before recency) from a title the viewer looked for or added from the TV."""
    return WANT_WEIGHT["add"] if g.get("add") else WANT_WEIGHT["find"] if g.get("find") else 0.0


def score(seeds, lists, hidden, have_ids, trending=None, fresh=None, nudge=None):
    """seeds: [{key, title, weight, match}], lists: {seed key: {"recommendations": [...], "similar": [...]}}.
    trending (cold start) and fresh (new titles in the favourite genres) join with a small weight and no reason.
    nudge: {candidate key: factor} from the viewer's actions on the TV (see nudges).
    Returns candidates sorted by score: [{key, media, id, raw, score, because: {seed title: part}, genres}]."""
    nudge = nudge or {}
    profile = genre_profile(seeds)
    cands = {}

    def add(r, media, part, reason):
        key = "%s:%d" % (media, r["id"])
        c = cands.setdefault(key, {"key": key, "media": media, "id": r["id"], "raw": r, "base": 0.0,
                                   "because": {}, "genres": r.get("genre_ids") or []})
        c["base"] += part
        if reason and part > 0:
            c["because"][reason] = c["because"].get(reason, 0) + part

    for s in seeds:
        m = s.get("match")
        if not m:
            continue
        for kind, coef in COEF.items():
            for rank, r in enumerate((lists.get(s["key"]) or {}).get(kind) or []):
                add(r, r.get("media_type") or m["media"], s["weight"] * coef / (1 + rank), s["title"])
    for rank, r in enumerate(trending or []):            # cold start filler
        media = r.get("media_type")
        if media in ("tv", "movie"):
            add(r, media, 0.3 / (1 + rank), None)
    for rank, r in enumerate(fresh or []):               # new releases: they have few neighbours yet
        if r.get("media_type") in ("tv", "movie"):
            add(r, r["media_type"], 0.4 / (1 + rank / 4.0), None)

    hidden_genres = [h.get("genres") or [] for h in hidden.values()]
    # watched titles TMDB could not match (spelled "е" for "ё", say) still must not be suggested back
    watched_names = {_norm(s["title"]) for s in seeds if not s["key"].startswith("person:")}
    out = []
    for c in cands.values():
        if c["key"] in hidden or c["key"] in have_ids or c["base"] <= 0:
            continue
        r = c["raw"]
        if _norm(r.get("name") or r.get("title")) in watched_names or \
                _norm(r.get("original_name") or r.get("original_title")) in watched_names:
            continue
        r = c["raw"]
        if (r.get("vote_count") or 0) >= MIN_RATING_VOTES and (r.get("vote_average") or 0) < MIN_RATING:
            continue
        gvec = {g: 1.0 for g in c["genres"]}
        sim = _cos(profile, gvec) if profile and all(v > 0 for v in profile.values()) else 0.0
        s = c["base"] * (1 + 0.5 * max(0.0, sim)) * _quality(c["raw"])
        for hg in hidden_genres:                          # look-alikes of "not interested" sink a bit
            s *= 1 - 0.3 * _jaccard(c["genres"], hg)
        c["score"] = s * nudge.get(c["key"], 1.0)
        out.append(c)
    out.sort(key=lambda c: -c["score"])
    return out


def seed_caps(seeds, n=ROW, floor=PER_SEED):
    """How many cards each seed may fill: its share of the positive interest, at least `floor`.
    One series watched a lot should fill most of the row, not just 3 cards."""
    pos = {s["title"]: s["weight"] for s in seeds if s["weight"] > 0}
    total = sum(pos.values()) or 1.0
    return {t: max(floor, int(round(n * w / total))) for t, w in pos.items()}


def media_quota(seeds, n=ROW):
    """How many of the n cards are films. A series watched for 100 episodes outweighs any single film,
    so by weight alone films vanish from the row; use the mean of the films' share by count and by
    weight (80 films and 44 series watched -> about 5 films of 12)."""
    pos = [s for s in seeds if s["weight"] > 0]
    if not pos:
        return n // 2
    films = [s for s in pos if s["media"] == "movie"]
    by_count = len(films) / len(pos)
    by_weight = sum(s["weight"] for s in films) / (sum(s["weight"] for s in pos) or 1)
    return int(round(n * (by_count + by_weight) / 2))


def balanced(cands, seeds, n=ROW, caps=None):
    """Films and series picked separately (each with MMR), then merged by score."""
    k = media_quota(seeds, n)
    films = diversify([c for c in cands if c["media"] == "movie"], n=k, caps=caps)
    shows = diversify([c for c in cands if c["media"] != "movie"], n=n - len(films), caps=caps)
    if len(shows) < n - len(films):        # not enough series: let films fill the rest
        films = diversify([c for c in cands if c["media"] == "movie"], n=n - len(shows), caps=caps)
    return sorted(films + shows, key=lambda c: -c["score"])


def diversify(cands, n=ROW, per_seed=PER_SEED, lam=0.7, caps=None):
    """MMR: each pick is good and unlike the picks before it; per seed at most caps[seed] (or per_seed)."""
    caps = caps or {}
    if not cands:
        return []
    top = cands[0]["score"] or 1.0
    picked, used = [], {}
    pool = list(cands[:n * 5])
    while pool and len(picked) < n:
        best, best_v = None, None
        for c in pool:
            seed = max(c["because"], key=c["because"].get) if c["because"] else None
            if seed and used.get(seed, 0) >= caps.get(seed, per_seed):
                continue
            sim = max((_jaccard(c["genres"], p["genres"]) for p in picked), default=0.0)
            v = lam * c["score"] / top - (1 - lam) * sim
            if best_v is None or v > best_v:
                best, best_v = c, v
        if best is None:
            break
        pool.remove(best)
        picked.append(best)
        seed = max(best["because"], key=best["because"].get) if best["because"] else None
        if seed:
            used[seed] = used.get(seed, 0) + 1
    return picked


KEEP = ("id", "name", "title", "original_name", "original_title", "genre_ids", "vote_average", "vote_count",
        "first_air_date", "release_date", "overview", "poster_path", "backdrop_path", "popularity", "media_type")


def _trim(results, n=20):
    return [{k: r.get(k) for k in KEEP if r.get(k) is not None} for r in results[:n]]


def verify_extras(api, extras, seeds, hidden, have_ids, taken, looked=None):
    """The LLM's own suggestions, checked: each must exist on TMDB under that title (or original title)
    with the year within one, not be watched, hidden, already in the row, or poorly rated.
    Returns candidates like score() makes, marked source="llm". `looked` remembers the lookups
    (the model names the same titles day after day)."""
    watched = {_norm(s["title"]) for s in seeds}
    looked = {} if looked is None else looked
    out = []
    for e in extras:
        if _norm(e["title"]) in watched or (e.get("original_title") and _norm(e["original_title"]) in watched):
            continue
        lk = "%s|%s|%s|%s" % (e["media"], _norm(e["title"]), _norm(e.get("original_title")), e.get("year") or "")
        got = looked.get(lk)
        if got and time.time() - got.get("at", 0) < LOOKUP_TTL:
            hit = got.get("hit")
            if not hit:
                continue
        else:
            hit = _lookup(api, e)
            looked[lk] = {"at": time.time(), "hit": _trim([hit])[0] if hit else None}
            if not hit:
                print("hplayer: recommendations: the LLM's %r (%s) is not on TMDB, dropped" % (e["title"], e.get("year")))
                continue
        key = "%s:%d" % (e["media"], hit["id"])
        if key in have_ids or key in hidden or key in taken:
            continue
        if _norm(hit.get("name") or hit.get("title")) in watched or _norm(hit.get("original_name") or hit.get("original_title")) in watched:
            continue
        if (hit.get("vote_count") or 0) >= MIN_RATING_VOTES and (hit.get("vote_average") or 0) < MIN_RATING:
            continue
        taken.add(key)
        out.append({"key": key, "media": e["media"], "id": hit["id"], "raw": hit, "base": 0.0, "score": 0.0,
                    "because": {}, "genres": hit.get("genre_ids") or [], "why": e["why"], "source": "llm"})
    return out


def _lookup(api, e):
    """The TMDB result for a title the LLM named: same title or original title, the year within one."""
    want = {_norm(e["title"]), _norm(e.get("original_title"))} - {""}
    for q in [e["title"], e.get("original_title")]:
        if not q:
            continue
        params = {"query": q}
        if e.get("year"):
            params["first_air_date_year" if e["media"] == "tv" else "year"] = e["year"]
        for r in (api.get("/search/" + e["media"], **params).get("results") or [])[:5]:
            names = {_norm(r.get("name") or r.get("title")), _norm(r.get("original_name") or r.get("original_title"))}
            y = _year(r)
            if names & want and (not e.get("year") or not y or abs(y - e["year"]) <= 1):
                return r
    return None


def aired(details):
    """{season: episodes aired} from TMDB /tv/{id} details (specials, season 0, left out)."""
    last = details.get("last_episode_to_air") or {}
    ls, le = last.get("season_number") or 0, last.get("episode_number") or 0
    out = {}
    for se in details.get("seasons") or []:
        n = se.get("season_number") or 0
        if n < 1 or (ls and n > ls):
            continue
        out[n] = le if n == ls else (se.get("episode_count") or 0)
    return out


def left_after(pos, counts):
    """(next (season, episode), left in that season, left in all) after `pos`, or None if all is watched."""
    season, ep = pos
    if season not in counts and counts and season > max(counts):
        return None
    left_season = max(0, counts.get(season, 0) - ep)
    later = sum(n for s, n in counts.items() if s > season)
    if left_season + later <= 0:
        return None
    nxt = (season, ep + 1) if left_season else (min(s for s in counts if s > season and counts[s]), 1)
    return nxt, left_season, left_season + later


def unfinished(api, seeds, cache, hidden, marked, library=()):
    """Series from the watch history that were watched for a while and have episodes left after where
    the viewer stopped. Not series in the library (`library`: normalised names), watched or not: they
    have their own "Continue" row, and their history position is older than what was watched here."""
    out = []
    for s in seeds:
        m = s.get("match")
        if s["media"] != "tv" or not s.get("pos") or not m or s.get("lib") or s["weight"] <= 0:
            continue
        if _norm(s["title"]) in library:
            continue
        if s.get("rating") is not None and s["rating"] < RATING_NEUTRAL:
            continue                       # rated low: not a series to come back to
        season, ep = s["pos"]
        if (season - 1) * EPISODES_PER_SEASON + ep < UNFINISHED_MIN:
            continue
        key = "tv:%d" % m["id"]
        if key in hidden or key in marked:
            continue
        ck = key + ":details"
        det = cache.get(ck)
        if not det or time.time() - det.get("at", 0) > LIST_TTL:
            d = api.get("/tv/%d" % m["id"])
            det = {"at": time.time(), "counts": {str(k): v for k, v in aired(d).items()},
                   "raw": dict(_trim([d])[0], genre_ids=[g["id"] for g in d.get("genres") or []])}
            cache[ck] = det
        got = left_after((season, ep), {int(k): v for k, v in det["counts"].items()})
        if not got:
            continue
        (ns, ne), left_season, left = got
        out.append({"key": key, "media": "tv", "id": m["id"], "raw": det["raw"], "because": {}, "score": s["weight"],
                    "genres": det["raw"].get("genre_ids") or [], "source": "unfinished",
                    "next": [ns, ne], "left": left, "left_season": left_season, "stopped": [season, ep]})
    out.sort(key=lambda c: -c["score"])
    return out[:UNFINISHED]


def credits(api, media, tid, cache):
    """{makers: [[id, name]], cast: [[id, name]]} of a title: directors (films) or creators (series),
    and the first 5 billed actors. One TMDB call, cached for a week."""
    ck = "credits2:%s:%d" % (media, tid)      # 2: with the collection (franchise) id
    got = cache.get(ck)
    if not got or time.time() - got.get("at", 0) > LIST_TTL:
        d = api.get("/%s/%d" % (media, tid), append_to_response="credits")
        cr = d.get("credits") or {}
        makers = [[c["id"], c["name"]] for c in (d.get("created_by") or [])] if media == "tv" else \
                 [[c["id"], c["name"]] for c in cr.get("crew") or [] if c.get("job") == "Director"]
        cast = [[c["id"], c["name"]] for c in sorted(cr.get("cast") or [], key=lambda c: c.get("order", 99))[:5]]
        coll = (d.get("belongs_to_collection") or {}).get("id")
        got = {"at": time.time(), "makers": makers, "cast": cast, "collection": coll}
        cache[ck] = got
    return got


def favourite_people(api, seeds, cache):
    """People behind several of the most-liked titles: [{id, name, role, weight, titles}], strongest
    first. A maker counts with the title's weight, an actor with half of it (less telling of taste).
    Titles of one franchise (a TMDB collection) count once: two Fantastic Four films made six
    "favourite actors" before (seen live)."""
    liked = [s for s in seeds if s["weight"] > 0 and s.get("match")]
    chosen = [s for s in liked if s["media"] == "movie"][:PEOPLE_FILMS] + \
             [s for s in liked if s["media"] == "tv"][:PEOPLE_SERIES]
    people = {}
    for s in chosen:
        m = s["match"]
        cr = credits(api, m["media"], m["id"], cache)
        unit = "c%s" % cr["collection"] if cr.get("collection") else s["key"]
        for role, lst, k in (("maker", cr["makers"], 1.0), ("actor", cr["cast"], 0.5)):
            for pid, name in lst:
                p = people.setdefault(pid, {"id": pid, "name": name, "role": role, "weight": 0.0,
                                            "titles": [], "units": set()})
                if role == "maker":
                    p["role"] = "maker"
                if unit in p["units"]:
                    continue
                p["units"].add(unit)
                p["titles"].append(s["title"])
                p["weight"] += s["weight"] * k
    keep = [p for p in people.values() if len(p["units"]) >= PEOPLE_MIN[p["role"]]]
    for p in keep:
        del p["units"]
    keep.sort(key=lambda p: -p["weight"])
    return keep[:PEOPLE_TOP]


def person_works(api, person, cache):
    """A favourite person's other works, most popular first: what they directed or created (makers),
    or played a leading part in (actors). Cached for a week."""
    ck = "person:%d" % person["id"]
    got = cache.get(ck)
    if not got or time.time() - got.get("at", 0) > LIST_TTL:
        d = api.get("/person/%d/combined_credits" % person["id"])
        if person["role"] == "maker":
            works = [w for w in d.get("crew") or [] if w.get("job") in MAKER_JOBS]
        else:
            works = [w for w in d.get("cast") or [] if w.get("order") is None or w.get("order") <= 3]
        seen, out = set(), []
        for w in sorted(works, key=lambda w: -(w.get("popularity") or 0)):
            if w.get("media_type") in ("tv", "movie") and (w.get("vote_count") or 0) >= 50 and w["id"] not in seen:
                seen.add(w["id"])
                out.append(w)
        got = {"at": time.time(), "recommendations": _trim(out, 12)}
        cache[ck] = got
    return got


def fresh_titles(api, seeds, cache, year=None):
    """New films and series (this year and the last) in the three favourite genres, most popular
    first: they have too few "watched together" neighbours to come up otherwise. Cached for a day."""
    year = year or int(time.strftime("%Y"))
    top = [g for g, w in sorted(genre_profile(seeds).items(), key=lambda x: -x[1]) if w > 0][:3]
    if not top:
        return []
    out = []
    for media, field in (("movie", "primary_release_date.gte"), ("tv", "first_air_date.gte")):
        ck = "discover:%s:%s" % (media, ",".join(map(str, top)))
        got = cache.get(ck)
        if not got or time.time() - got.get("at", 0) > FRESH_TTL:
            res = api.get("/discover/" + media, sort_by="popularity.desc", with_genres="|".join(map(str, top)),
                          **{field: "%d-01-01" % (year - FRESH_YEARS), "vote_count.gte": 30}).get("results") or []
            got = {"at": time.time(), "results": _trim([dict(r, media_type=media) for r in res])}
            cache[ck] = got
        out += got["results"]
    return out


def franchise_next(api, seeds, cache, have, hidden):
    """The next parts of franchises (TMDB collections) the viewer has started: every released part
    not watched yet, in release order, two per franchise at most."""
    out, done = [], set()
    year = int(time.strftime("%Y"))
    for s in seeds:
        m = s.get("match")
        if s["weight"] <= 0 or not m or m["media"] != "movie":
            continue
        cr = cache.get("credits2:movie:%d" % m["id"]) or {}
        coll = cr.get("collection")
        if not coll or coll in done:
            continue
        done.add(coll)
        ck = "coll:%d" % coll
        got = cache.get(ck)
        if not got or time.time() - got.get("at", 0) > LIST_TTL:
            d = api.get("/collection/%d" % coll)
            got = {"at": time.time(), "name": d.get("name"), "parts": _trim(
                sorted(d.get("parts") or [], key=lambda r: r.get("release_date") or "9999"), 30)}
            cache[ck] = got
        n = 0
        for r in got["parts"]:
            key = "movie:%d" % r["id"]
            y = _year(r)
            if key in have or key in hidden or not y or y > year or n >= 2:
                continue
            if (r.get("vote_count") or 0) >= MIN_RATING_VOTES and (r.get("vote_average") or 0) < MIN_RATING:
                continue
            n += 1
            out.append({"key": key, "media": "movie", "id": r["id"], "raw": r, "base": 0.0,
                        "score": s["weight"] * _quality(r), "because": {s["title"]: 1.0},
                        "genres": r.get("genre_ids") or []})
    return out


def engine_rows(seeds, cands, people, franchise=(), genre_names=None, year=None, genres=False):
    """Rows the engine puts together without the LLM, in the order they are worth showing:
    [{title, kind, items}]. "Because you watched" goes to the most recent of the most liked titles,
    so it changes as the viewer watches; genre rows only when asked (no LLM themes to show)."""
    year = year or int(time.strftime("%Y"))
    def row(title, kind, items):
        return {"title": title, "kind": kind, "items": items[:ROW_MAX * 2]}

    because, persons, extra = [], [], []
    liked = sorted([s for s in seeds if s["weight"] > 0 and s.get("match")], key=lambda s: -s["weight"])[:15]
    for s in sorted(liked, key=lambda s: -(s.get("last") or 0))[:BECAUSE_ROWS * 2]:
        items = sorted([c for c in cands if c["because"].get(s["title"], 0) > 0],
                       key=lambda c: -c["because"][s["title"]])
        if len(items) >= ROW_MIN:
            because.append(row("Because you watched " + s["title"], "because", items))
    for p in people[:PEOPLE_ROWS * 2]:
        items = [c for c in cands if c["because"].get(p["name"], 0) > 0]
        if len(items) >= ROW_MIN:
            persons.append(row(("More from " if p["role"] == "maker" else "With ") + p["name"], "person", items))
    new = [c for c in cands if (_year(c["raw"]) or 0) >= year - FRESH_YEARS]
    gems = [c for c in cands if (c["raw"].get("vote_average") or 0) >= GEM_RATING
            and GEM_VOTES[0] <= (c["raw"].get("vote_count") or 0) <= GEM_VOTES[1]]
    out = []
    for i in range(max(BECAUSE_ROWS, PEOPLE_ROWS)):      # interleaved: not three "Because you watched" in a row
        out += because[i:i + 1] + persons[i:i + 1]
        if i == 0:
            out.append(row("New for you", "new", new))
            out.append(row("Continue the franchise", "franchise", list(franchise)))
        if i == 1:
            out.append(row("Hidden gems", "gems", gems))
    if genres:
        for g, w in sorted(genre_profile(seeds).items(), key=lambda x: -x[1])[:4]:
            name = (genre_names or {}).get(g)
            if w > 0 and name:
                out.append(row("Best of " + name.lower(), "genre", [c for c in cands if g in c["genres"]]))
    return out


def mix_rows(themed, engine, main=()):
    """The "For you" rows: the LLM's themes and the engine's rows taken in turn, each title in at most
    APPEARS rows, the engine's rows also without the main row's titles (the LLM's themes may repeat a
    pick: the model chose that) and with the titles not shown yet first. Rows left short are dropped."""
    seen, out = {}, []
    main = set(main)
    t, e = list(themed), list(engine)
    order = []
    while t or e:
        if t:
            order.append(t.pop(0))
        if e:
            order.append(e.pop(0))
    for r in order:
        llm_row = r.get("kind", "theme") == "theme"
        need = 3 if r.get("kind") == "franchise" else ROW_MIN
        items, pool = [], r["items"]
        if not llm_row:      # the engine's rows show what is not on the screen yet first
            pool = sorted(pool, key=lambda c: seen.get(c["key"], 0) > 0)
        for c in pool:
            if seen.get(c["key"], 0) >= APPEARS or (not llm_row and c["key"] in main):
                continue
            if c["key"] in {x["key"] for x in items}:
                continue
            items.append(c)
            if len(items) >= ROW_MAX:
                break
        if len(items) < need:
            continue
        for c in items:
            seen[c["key"]] = seen.get(c["key"], 0) + 1
        out.append({"title": r["title"], "kind": r.get("kind", "theme"), "items": items})
        if len(out) >= ALL_ROWS:
            break
    return out


IMG_PATH = re.compile(r"^/[\w.-]{1,100}$")


def present(c):
    r = c["raw"]
    because = sorted(c["because"], key=c["because"].get, reverse=True)[:2]
    # the TV puts these in a CSS url('...'): a TMDB picture path and nothing else (no quotes, brackets, spaces)
    r = dict(r, poster_path=r.get("poster_path") if IMG_PATH.match(str(r.get("poster_path") or "")) else None,
             backdrop_path=r.get("backdrop_path") if IMG_PATH.match(str(r.get("backdrop_path") or "")) else None)
    return {"key": c["key"], "media": c["media"], "tmdb": c["id"],
            "title": r.get("name") or r.get("title"), "original_title": r.get("original_name") or r.get("original_title"),
            "year": _year(r), "overview": r.get("overview") or "", "rating": round(r.get("vote_average") or 0, 1),
            "votes": r.get("vote_count") or 0, "genres": c["genres"],
            "poster": IMG + "w342" + r["poster_path"] if r.get("poster_path") else None,
            "backdrop": IMG + "w1280" + r["backdrop_path"] if r.get("backdrop_path") else None,
            "thumb": IMG + "w300" + r["backdrop_path"] if r.get("backdrop_path") else
                     (IMG + "w342" + r["poster_path"] if r.get("poster_path") else None),
            "because": because, "why": c.get("why") or "", "source": c.get("source") or "engine",
            "score": round(c["score"], 4),
            **{k: c[k] for k in ("next", "left", "left_season", "stopped") if k in c}}


# ------------------------------------------------------------------ engine

class Recs:
    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, "recs.json")
        self.lock = threading.Lock()
        self.data = {"computed": 0, "items": [], "matches": {}, "hidden": {}, "error": None, "history": [], "lists": {},
                     "genres": {}, "llm": None, "watched": {}, "signals": {}, "later": {}}
        self._mtime = None
        self._load()
        self._running = False

    def _load(self):
        """Read the state file if it changed on disk: `python3 recs.py import` writes it from another
        process while the server runs, and saving our older copy over it would lose the import."""
        try:
            mtime = os.path.getmtime(self.path)
            if mtime == self._mtime:
                return
            with open(self.path, encoding="utf-8") as f:
                self.data.update(json.load(f))
            self._mtime = mtime
        except (OSError, ValueError):
            pass

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False)
        os.replace(tmp, self.path)
        self._mtime = os.path.getmtime(self.path)

    def status(self):
        with self.lock:
            self._load()
            return {"items": self.data["items"], "unfinished": self.data.get("unfinished") or [],
                    "rows": self.data.get("rows") or [],
                    "later": sorted((dict(v, key=k, source="later") for k, v in (self.data.get("later") or {}).items()),
                                    key=lambda x: -(x.get("at") or 0)),
                    "computed": self.data["computed"], "error": self.data.get("error"),
                    "has_key": bool(load_key(self.state_dir)), "llm": self.data.get("llm"),
                    "rated": {k: r["rating"] for k, r in (self.data.get("rated") or {}).items()},
                    "ratings": sorted(({k: r.get(k) for k in ("title", "year", "media", "rating", "at", "sent", "error")}
                                       for r in (self.data.get("rated") or {}).values()), key=lambda r: -r["at"]),
                    "running": self._running, "hidden": len(self.data.get("hidden") or {}),
                    "watched": len(self.data.get("watched") or {}),
                    "signals": signal_counts(self.data.get("signals") or {}),
                    "actions": [{"label": l, "titles": t} for l, t in signal_profile(self.data.get("signals") or {})],
                    # for the admin page: what the taste is built from
                    "people": self.data.get("people") or [],
                    "hidden_titles": [h.get("title") for h in (self.data.get("hidden") or {}).values() if h.get("title")],
                    "watched_titles": [w.get("title") for w in (self.data.get("watched") or {}).values() if w.get("title")],
                    "history": len(self.data.get("history") or []) + len(self.data.get("kept") or [])}

    def remember(self, entries):
        """What was watched here, kept before its files and progress are deleted, so the taste stays:
        [{title, year, media, episodes (series), at}]. Stored apart from the imported history ("kept"),
        which an import replaces whole; for the same title the bigger count wins."""
        def n(e):
            if e.get("episodes") is not None:
                return e["episodes"]
            return (max(1, e.get("season") or 1) - 1) * EPISODES_PER_SEASON + (e.get("episode") or 0)
        with self.lock:
            hist = self.data.setdefault("kept", [])
            index = {h["media"] + ":" + _norm(h["title"]): h for h in hist}
            for e in entries:
                old = index.get(e["media"] + ":" + _norm(e["title"]))
                if old is None:
                    hist.append(e)
                    index[e["media"] + ":" + _norm(e["title"])] = e
                elif e["media"] == "movie" or n(e) >= n(old):
                    old.update(episodes=max(n(e), n(old)) if e["media"] == "tv" else None,
                               at=max(old.get("at") or 0, e["at"]), year=old.get("year") or e.get("year"))
            self._save()
        return len(entries)

    def import_history(self, entries):
        """Replace the imported watch history (see parse_history)."""
        with self.lock:
            self.data["history"] = entries
            self.data["computed"] = 0              # recompute on the next request
            self._save()
        return len(entries)

    def hide(self, key):
        with self.lock:
            self._load()
            it = self._find(key)
            self.data["hidden"][key] = {"title": it["title"] if it else None, "genres": it["genres"] if it else [],
                                        "at": time.time()}
            self._drop(key)
            self._save()

    def _find(self, key):
        return next((i for lst in self._lists() for i in lst if i["key"] == key), None)

    def _lists(self):
        later = [dict(v, key=k) for k, v in (self.data.get("later") or {}).items()]
        return [self.data.get("items") or [], self.data.get("unfinished") or [], later] + \
               [r["items"] for r in self.data.get("rows") or []]

    def _drop(self, key):
        (self.data.get("later") or {}).pop(key, None)     # watched or not interested: not "later" any more
        self.data["items"] = [i for i in self.data.get("items") or [] if i["key"] != key]
        self.data["unfinished"] = [i for i in self.data.get("unfinished") or [] if i["key"] != key]
        for r in self.data.get("rows") or []:
            r["items"] = [i for i in r["items"] if i["key"] != key]

    def watched(self, key):
        """Already watched: out of the row now, and a positive seed on the next recompute. Not "hidden":
        the viewer liked it, so its look-alikes should not sink."""
        with self.lock:
            self._load()
            it = self._find(key)
            if not it:
                return False
            self.data["watched"][key] = {"title": it.get("title"), "year": it.get("year"), "media": it.get("media"),
                                         "tmdb": it.get("tmdb"), "genres": it.get("genres") or [], "at": time.time()}
            self._drop(key)
            self._save()
        return True

    def signal(self, events, now=None):
        """What the viewer did on the TV, without being asked: [{key, kind, title, year, media, tmdb, genres}].
        kind: "shown" (on the screen: a carousel slide, a card the focus passed over; counted once a day),
        "open" (the title page), "back" (left the title page doing nothing), "find" (Find on sites),
        "add" (added from the sites). Read by nudges / want_weight on the next recompute; the row on the
        TV does not change now, so nothing jumps under the remote."""
        now = now or time.time()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        n = 0
        with self.lock:
            self._load()
            sig = self.data.setdefault("signals", {})
            for e in events or []:
                key, kind = str(e.get("key") or ""), e.get("kind")
                if not KEY_RE.match(key) or kind not in ("shown", "open", "back", "find", "add"):
                    continue
                g = sig.setdefault(key, {})
                # any device at home may call this: keep only well-formed, short fields (they are stored, and
                # titles go into the LLM's prompt)
                if e.get("title") and not g.get("title"):
                    g["title"] = str(e["title"])[:120]
                if not g.get("year") and str(e.get("year") or "").isdigit() and 1880 < int(e["year"]) < 2100:
                    g["year"] = int(e["year"])
                if not g.get("genres") and isinstance(e.get("genres"), list):
                    g["genres"] = [int(x) for x in e["genres"][:8] if isinstance(x, int) and not isinstance(x, bool)]
                g["tmdb"] = int(key.split(":")[1])
                g["media"] = key.split(":")[0]
                if kind == "shown":
                    if g.get("day") == day:
                        continue
                    g["day"], g["shown"] = day, (g.get("shown") or 0) + 1
                elif kind == "open":
                    g["opened"] = (g.get("opened") or 0) + 1
                elif kind == "back":
                    g["backs"] = (g.get("backs") or 0) + 1
                else:
                    g[kind] = now
                    if kind == "add":                     # it is in the library now
                        (self.data.get("later") or {}).pop(key, None)
                g["at"] = now
                n += 1
            for k in [k for k, g in sig.items() if now - (g.get("at") or 0) > SIGNAL_TTL]:
                del sig[k]
            if n:
                self._save()
        return n

    def _fetch(self, key, api=None):
        """A title by its key, as TMDB has it: what a request from the TV says beyond the key is not trusted."""
        media, tid = key.split(":")
        d = (api or TMDB(load_key(self.state_dir))).get("/%s/%s" % (media, tid))
        if not d.get("id"):
            raise ValueError("not on TMDB")
        d["genre_ids"] = [g["id"] for g in d.get("genres") or [] if isinstance(g, dict) and isinstance(g.get("id"), int)]
        return present({"key": key, "media": media, "id": int(tid), "raw": d, "because": {}, "genres": d["genre_ids"], "score": 0.0})

    def rate(self, key, rating, day=None, review=None, api=None):
        """The viewer's own rating, 1-10 (the TV shows it as half stars). It replaces an imported one, and
        waits in to_send() for the account it goes to. day: "YYYY-MM-DD" when it was watched here, for the diary."""
        key = str(key or "")
        if not KEY_RE.match(key):
            raise ValueError("bad key")
        if isinstance(rating, bool) or rating not in range(1, 11):
            raise ValueError("a rating is a whole number, 1-10")
        it = self._fetch(key, api)
        with self.lock:
            self._load()
            rated = self.data.setdefault("rated", {})
            old = rated.get(key) or {}
            rated[key] = {"title": it["title"], "year": it["year"], "media": it["media"], "tmdb": it["tmdb"],
                          "genres": it["genres"], "rating": int(rating), "at": time.time(), "day": day,
                          "review": str(review or "").strip()[:5000] or old.get("review"),
                          "diary": old.get("diary"), "sent": False, "error": None}
            self.data["hidden"].pop(key, None)       # the stars say it better: a low rating already is "not for me"
            self.data["watched"].pop(key, None)
            self._drop(key)
            self._save()

    def to_send(self):
        """Films rated here and not in the viewer's account yet, oldest first: [(key, film)], see playlist.rate.
        One diary entry per film: rated again, only the rating is sent."""
        # ponytail: a rewatch adds no second diary entry; send one with rewatch=True if that is missed
        with self.lock:
            self._load()
            left = [(k, r) for k, r in (self.data.get("rated") or {}).items() if r["media"] == "movie" and not r.get("sent")]
        return [(k, {"tmdb": r["tmdb"], "rating": r["rating"], "watched": None if r.get("diary") else r.get("day"),
                     "review": r.get("review")}) for k, r in sorted(left, key=lambda x: x[1]["at"])]

    def sent(self, key, film, error=None, unsure=False):
        """How sending went. unsure: asked, but the answer never came. Then the diary entry is taken as made and
        only the rating goes again: setting it twice is harmless, a second entry in the diary is not."""
        with self.lock:
            self._load()
            r = (self.data.get("rated") or {}).get(key)
            if not r:
                return
            if not error or unsure:
                r["diary"] = r.get("diary") or film.get("watched")
                r["review"] = None
            r["error"] = error
            r["sent"] = not error and r["rating"] == film["rating"]     # rated again meanwhile: goes once more
            self._save()

    def later(self, key, on=True, api=None):
        """Save a title for later (the TV's title page), or take it off. Only the key comes from the request:
        any device at home may call this, so the title, year, genres, overview and pictures (shown on the TV,
        and the title in the LLM's prompt) are TMDB's, fetched by the id here."""
        key = str(key or "")
        if not KEY_RE.match(key):
            raise ValueError("bad key")
        entry = None
        if on:
            it = self._fetch(key, api)
            entry = {k: it.get(k) for k in ("title", "original_title", "year", "media", "tmdb", "genres", "overview",
                                             "rating", "votes", "poster", "backdrop", "thumb")}
            entry["at"] = time.time()
        with self.lock:
            self._load()
            lst = self.data.setdefault("later", {})
            if entry:
                lst[key] = entry
            else:
                lst.pop(key, None)
            self._save()
        return on

    def lookup(self, title, media, year=None, api=None):
        """A library title (a series on its page, a film that just ended) as a TMDB title the TV can show and
        ask "More like this" about: the engine's cached match, else a search; details cached for a week."""
        api = api or TMDB(load_key(self.state_dir))
        seed = {"key": media + ":" + _norm(title), "title": title, "media": media, "year": year}
        with self.lock:
            self._load()
            matches = dict(self.data.get("matches") or {})
            got = (self.data.get("lib_items") or {}).get(seed["key"])
        if got and time.time() - got.get("at", 0) < LIST_TTL:
            return got["item"]
        m = match(api, seed, matches)
        if not m:
            return None
        d = api.get("/%s/%d" % (media, m["id"]))
        d["genre_ids"] = [g["id"] for g in d.get("genres") or [] if isinstance(g, dict) and "id" in g]
        item = dict(present({"key": "%s:%d" % (media, m["id"]), "media": media, "id": m["id"], "raw": d,
                             "because": {}, "genres": d["genre_ids"], "score": 0.0}), source="lib")
        with self.lock:
            cache = self.data.setdefault("lib_items", {})
            cache[seed["key"]] = {"at": time.time(), "item": item}
            for k in [k for k, v in cache.items() if time.time() - v.get("at", 0) > LIST_TTL]:
                del cache[k]
            self._save()
        return item

    def is_title(self, key, title):
        """Whether a film in the library, by its name there, is this TMDB title (as matched before)."""
        with self.lock:
            k = "movie:" + _norm(title)
            m = (self.data.get("matches") or {}).get(k)
            lib = (self.data.get("lib_items") or {}).get(k)
        return key in ("%s:%d" % (m["media"], m["id"]) if m else None, lib["item"]["key"] if lib else None)

    def next_air(self, title, after, api=None):
        """The episode of a series that follows `after` (season, episode), by TMDB: {season, episode, date (None
        while not announced), ended}, or None when TMDB does not know the series."""
        api = api or TMDB(load_key(self.state_dir))
        it = self.lookup(title, "tv", api=api)
        if not it:
            return None
        s = after[0]
        d = api.get("/tv/%d" % it["tmdb"], append_to_response="season/%d,season/%d" % (s, s + 1))
        eps = [x for n in (s, s + 1) for x in (d.get("season/%d" % n) or {}).get("episodes") or []]
        later = [x for x in eps if (x["season_number"], x["episode_number"]) > tuple(after)]
        x = min(later, key=lambda x: (x["season_number"], x["episode_number"]), default={})
        return {"season": x.get("season_number"), "episode": x.get("episode_number"), "date": x.get("air_date") or None,
                "ended": d.get("status") in ("Ended", "Canceled")}

    def like_questions(self, item, chat_fn=None):
        """The 2-3 questions the TV asks before "More like this" ([{q, multi, options}]), remembered per
        title; [] without an LLM key or when it fails: the TV then goes straight to the titles."""
        key = like_q_key(item)    # the title's id AND what the request says it is: a wrong title cannot poison the real one
        with self.lock:
            self._load()
            got = (self.data.get("like_q") or {}).get(key)
        if got and time.time() - got.get("at", 0) < LIKE_Q_TTL:
            return got["questions"]
        k = llm.load_key(self.state_dir) if chat_fn is None else "test"
        if not k:
            return []
        try:
            qs, _ = llm.like_questions(k, item, lang=LANG, chat_fn=chat_fn)
        except Exception as e:
            print("hplayer: more like this: no questions from the LLM:", e)
            return []
        if qs:
            with self.lock:
                cache = self.data.setdefault("like_q", {})
                cache[key] = {"at": time.time(), "questions": qs}
                for k2 in [k2 for k2, v in cache.items() if time.time() - v.get("at", 0) > LIKE_Q_TTL]:
                    del cache[k2]
                self._save()
        return qs

    def like(self, item, answers, items, progress, is_watched=None, api=None, chat_fn=None):
        """Titles like `item` along the viewer's answers, each checked on TMDB like the LLM's own titles
        (exists, not watched, not hidden, rating floor). Without an LLM key, or when it fails or names
        nothing that checks out: TMDB's "watched together" list for the title. The answers are kept for
        the taste profile: the viewer told us what they like, it would be a waste to forget it."""
        api = api or TMDB(load_key(self.state_dir))
        with self.lock:
            self._load()
            hidden = dict(self.data.get("hidden") or {})
            history = list(self.data.get("history") or []) + list(self.data.get("kept") or [])
            marked = dict(self.data.get("watched") or {})
            people = list(self.data.get("people") or [])
            looked = {k: v for k, v in (self.data.get("looked") or {}).items()
                      if time.time() - v.get("at", 0) < LOOKUP_TTL}
            # kept for the taste only as the questions and options this server got from the LLM for this title:
            # an answer is a choice, never free text a device on the network made up
            asked_q = {q["q"]: q["options"] for q in ((self.data.get("like_q") or {}).get(like_q_key(item)) or {}).get("questions") or []}
            kept = [{"q": a["q"], "picked": [x for x in a.get("picked") or [] if x in asked_q[a["q"]]]}
                    for a in answers or [] if a.get("q") in asked_q]
            kept = [a for a in kept if a["picked"]]
            if kept:
                asked = [a for a in self.data.get("asked") or [] if a.get("key") != item["key"]]
                asked.insert(0, {"key": item["key"], "title": str(item.get("title") or "")[:120], "at": time.time(),
                                 "answers": kept})
                self.data["asked"] = asked[:ASKED_KEEP]
                self._save()
        seeds = seeds_from(items, progress, is_watched=is_watched, history=history) + marked_seeds(marked)
        have, taken = set(marked), {item["key"]}
        out, k = [], llm.load_key(self.state_dir) if chat_fn is None else "test"
        if k:
            try:
                own, _ = llm.like_titles(k, item, answers, llm.profile_text(seeds, hidden, people=people),
                                         n=LIKE_N, lang=LANG, chat_fn=chat_fn)
                out = verify_extras(api, own, seeds, hidden, have, taken, looked)
            except Exception as e:
                print("hplayer: more like this: the LLM failed, using TMDB's list:", e)
        if not out:
            media, tid = item["key"].split(":")
            watched = {_norm(s["title"]) for s in seeds}
            for r in api.get("/%s/%s/recommendations" % (media, tid)).get("results") or []:
                key = "%s:%d" % (media, r["id"])
                if key in hidden or key in have or key in taken or \
                        _norm(r.get("name") or r.get("title")) in watched or \
                        ((r.get("vote_count") or 0) >= MIN_RATING_VOTES and (r.get("vote_average") or 0) < MIN_RATING):
                    continue
                taken.add(key)
                out.append({"key": key, "media": media, "id": r["id"], "raw": r, "score": 0.0, "because": {},
                            "genres": r.get("genre_ids") or []})
        with self.lock:
            self.data["looked"] = dict(self.data.get("looked") or {}, **looked)
            self._save()
        return [dict(present(c), source="like") for c in out[:LIKE_N]]

    def stale(self):
        return time.time() - self.data["computed"] > REFRESH

    def refresh_async(self, items, progress, is_watched=None):
        with self.lock:
            if self._running:
                return False
            self._running = True
        threading.Thread(target=self._refresh, args=(items, progress, is_watched), daemon=True, name="recs").start()
        return True

    def _refresh(self, items, progress, is_watched):
        try:
            self.compute(items, progress, is_watched)
        except NoKey as e:
            with self.lock:
                self.data["error"] = str(e)
        except Exception as e:     # network trouble etc.: keep the old row, try again next time
            with self.lock:
                self.data["error"] = "TMDB: %s" % e
            print("hplayer: recommendations failed:", e)
        finally:
            with self.lock:
                self._running = False

    def _genre_names(self, api):
        with self.lock:
            names = dict(self.data.get("genres") or {})
        if not names:
            for media in ("tv", "movie"):
                for g in api.get("/genre/%s/list" % media).get("genres") or []:
                    names[str(g["id"])] = g["name"]
            with self.lock:
                self.data["genres"] = names
        return {int(k): v for k, v in names.items()}

    def _llm_pick(self, seeds, hidden, cands, engine_row, api, chat_fn=None, have=None, people=None, looked=None,
                  actions=None):
        """The LLM picks the row from the shortlist and says why; the engine's row fills any gap.
        Returns (row, info) where info says what happened (shown in the admin)."""
        key = llm.load_key(self.state_dir) if chat_fn is None else "test"
        if not key or not cands:
            return engine_row, None, []
        t0 = time.time()
        try:
            picks, own, rows, usage = llm.rerank(key, seeds, hidden, cands, self._genre_names(api), ROW,
                                                 media_quota(seeds), lang=LANG, extras=EXTRAS, chat_fn=chat_fn,
                                                 people=people, rows=ROWS, actions=actions)
            for r in rows:
                r["own"] = r.get("own") or []
        except Exception as e:      # network, quota, bad answer: the engine's row is fine too
            print("hplayer: recommendations: LLM failed, using the engine's row:", e)
            return engine_row, {"model": llm.MODEL, "error": str(e)[:200], "at": time.time()}, []
        by_key = {c["key"]: c for c in cands}
        try:
            extras = verify_extras(api, own, seeds, hidden, have or set(), {p["key"] for p in picks}, looked)
        except Exception as e:     # TMDB trouble while checking: just no extras this time
            print("hplayer: recommendations: could not check the LLM's own titles:", e)
            extras = []
        themed, row_own = [], 0
        for r in rows:
            items = [by_key[k] for k in r["keys"]]
            try:
                mine = verify_extras(api, r["own"], seeds, hidden, have or set(), {c["key"] for c in items}, looked)
            except Exception as e:
                print("hplayer: recommendations: could not check a themed row's own titles:", e)
                mine = []
            row_own += len(mine)
            for i, x in enumerate(mine):          # spread over the row, not stuck at its end
                items.insert(min(len(items), 1 + i * 3), x)
            themed.append({"title": r["title"], "kind": "theme", "items": items})
        row = [dict(by_key[p["key"]], why=p["why"]) for p in picks[:ROW]]
        for c in engine_row:                        # fewer picks than slots: top up from the engine
            if len(row) >= ROW:
                break
            if c["key"] not in {r["key"] for r in row} | {x["key"] for x in extras}:
                row.append(c)
        for i, x in enumerate(extras):             # mixed in, not in a row of their own: 2nd, 6th, 10th...
            row.insert(min(len(row), 1 + i * 4), x)
        info = {"model": llm.MODEL, "picked": len(picks), "own": len(extras), "own_suggested": len(own),
                "rows": len(themed), "row_own": row_own,
                "seconds": round(time.time() - t0, 1),
                "cost": usage.get("cost"), "at": time.time()}
        print("hplayer: recommendations: LLM picked %d + %d of its own (%d suggested), %d themed rows (+%d own) in %.0f s (%s)"
              % (len(picks), len(extras), len(own), len(themed), row_own, info["seconds"], llm.MODEL))
        return row, info, themed

    def compute(self, items, progress, is_watched=None, api=None, chat_fn=None):
        api = api or TMDB(load_key(self.state_dir))
        with self.lock:
            self._load()
            matches = dict(self.data["matches"])
            hidden = dict(self.data["hidden"])
            history = list(self.data.get("history") or []) + list(self.data.get("kept") or [])
            marked = dict(self.data.get("watched") or {})
            signals = {k: dict(v) for k, v in (self.data.get("signals") or {}).items()}
            asked = list(self.data.get("asked") or [])
            later = dict(self.data.get("later") or {})
            rated = dict(self.data.get("rated") or {})
            cache = dict(self.data.get("lists") or {})
            looked = {k: v for k, v in (self.data.get("looked") or {}).items()
                      if time.time() - v.get("at", 0) < LOOKUP_TTL}
        seeds = seeds_from(items, progress, is_watched=is_watched, history=history)
        keys = {s["key"] for s in seeds}
        for s in marked_seeds(marked):         # "already watched": a positive seed, not a search
            if s["key"] not in keys:
                seeds.append(s)
                keys.add(s["key"])
        for s in marked_seeds({k: v for k, v in later.items() if k not in marked and k not in hidden},
                              weight_of=lambda g: LATER_WEIGHT):   # saved for later: wanted, and in its own row
            if s["key"] not in keys:
                seeds.append(s)
                keys.add(s["key"])
        wanted = {k: g for k, g in signals.items() if want_weight(g) and k not in marked and k not in hidden}
        for s in marked_seeds(wanted, weight_of=want_weight):   # looked for / added on the TV: a positive seed
            if s["key"] not in keys:
                s["want"] = True
                seeds.append(s)
                keys.add(s["key"])
        for s in seeds:
            if not s.get("match"):
                s["match"] = match(api, s, matches)
        for s in marked_seeds({k: v for k, v in rated.items() if k not in keys}):
            seeds.append(s)
        for s in seeds:                       # rated here: that is the opinion, whatever was imported or guessed
            mine = s["match"] and rated.get("%s:%d" % (s["match"]["media"], s["match"]["id"]))
            if mine:
                s.update(rating=mine["rating"], weight=round(rating_weight(mine["rating"]), 4), rated=True)
        live = {s["key"] for s in seeds}      # renamed or deleted titles drop out of the caches
        seeds = merge_same(seeds)
        lists = {}
        for s in seeds:
            m = s["match"]
            if not m:       # negative seeds too: what they lead to gets pushed down
                continue
            ck = "%s:%d" % (m["media"], m["id"])
            got = cache.get(ck)
            if not got or time.time() - got.get("at", 0) > LIST_TTL:
                got = {"at": time.time(),
                       "recommendations": _trim(api.get("/%s/%d/recommendations" % (m["media"], m["id"])).get("results") or [])}
                if not got["recommendations"]:
                    got["similar"] = _trim(api.get("/%s/%d/similar" % (m["media"], m["id"])).get("results") or [])
                cache[ck] = got
            lists[s["key"]] = got
        trending = None
        if len([s for s in seeds if s["weight"] > 0]) < 3:
            trending = api.get("/trending/all/week").get("results") or []
        # a title only looked for on the sites stays in the row (maybe they did not have it); added ones go
        have = {"%s:%d" % (s["match"]["media"], s["match"]["id"]) for s in seeds
                if s.get("match") and not (s.get("want") and not signals.get(s["key"], {}).get("add"))}
        have |= set(rated)
        have |= set(marked)                    # "already watched" never comes back in the row
        library = {_norm(it["series"]) for it in items if it.get("series")}
        unf = unfinished(api, seeds, cache, hidden, marked, library)
        people = favourite_people(api, seeds, cache)
        people_seeds = []
        for p in people:          # their other works compete with the "watched together" lists
            lists["person:%d" % p["id"]] = person_works(api, p, cache)
            people_seeds.append({"key": "person:%d" % p["id"], "title": p["name"], "media": "movie",
                                 "weight": p["weight"] * PEOPLE_COEF, "match": {"media": "movie", "id": 0, "genres": []}})
        try:
            fresh = fresh_titles(api, seeds, cache)
        except Exception as e:    # TMDB trouble: the rest still works
            print("hplayer: recommendations: new titles failed:", e)
            fresh = []
        cands = score(seeds + people_seeds, lists, hidden, have, trending, fresh, nudges(signals))
        engine_row = balanced(cands, seeds, caps=seed_caps(seeds))
        shortlist = balanced(cands, seeds, n=SHORTLIST, caps=seed_caps(seeds, n=SHORTLIST))
        picked, llm_info, themed = self._llm_pick(seeds, hidden, shortlist, engine_row, api, chat_fn, have, people,
                                                  looked, signal_profile(signals) + asked_profile(asked))
        try:
            franchise = franchise_next(api, seeds, cache, have, hidden)
        except Exception as e:
            print("hplayer: recommendations: franchises failed:", e)
            franchise = []
        genre_names = self._genre_names(api) if len(themed) < 3 else None
        rows = mix_rows(themed, engine_rows(seeds, cands, people, franchise, genre_names, genres=len(themed) < 3),
                        [c["key"] for c in picked])
        matches = {k: v for k, v in matches.items() if k in live}
        live_ids = {"%s:%d" % (v["media"], v["id"]) for v in matches.values() if v}
        people_ids = {"person:%d" % p["id"] for p in people}
        cache = {k: v for k, v in cache.items() if k in live_ids or k.split(":details")[0] in live_ids
                 or k in people_ids or (k.startswith("credits2:") and k[len("credits2:"):] in live_ids)
                 or (k.startswith(("coll:", "discover:")) and time.time() - v.get("at", 0) < LIST_TTL)}
        with self.lock:
            self.data.update(items=[present(c) for c in picked], unfinished=[present(c) for c in unf],
                             rows=[{"title": r["title"], "kind": r["kind"], "items": [present(c) for c in r["items"]]}
                                   for r in rows], looked=looked,
                             people=[{k: p[k] for k in ("name", "role", "titles")} for p in people],
                             matches=matches, lists=cache,
                             computed=time.time(), error=None, llm=llm_info)
            self._save()
        print("hplayer: recommendations: %d + %d rows from %d seeds, %d TMDB calls"
              % (len(picked), len(rows), len(seeds), api.calls))
        return self.data["items"]


if __name__ == "__main__":
    # python3 recs.py import history.txt   -- import a watch history copied from a site (see parse_history)
    import sys
    root = os.path.dirname(os.path.abspath(__file__))
    if len(sys.argv) >= 3 and sys.argv[1] == "import":
        entries = []
        for path in sys.argv[2:]:     # all at once: an import replaces the one before it
            with open(path, encoding="utf-8-sig") as f:
                got = parse_import(f.read())
            print("%s: %d titles" % (path, len(got)))
            entries += got
        n = Recs(os.path.join(root, "state")).import_history(entries)
        print("imported %d titles (%d series, %d films, %d with a rating); restart not needed, recomputed on next request"
              % (n, sum(e["media"] == "tv" for e in entries), sum(e["media"] == "movie" for e in entries),
                 sum(e.get("rating") is not None for e in entries)))
    else:
        print("usage: python3 recs.py import <file>...   (watch history pages, or JSON lists: see parse_import)")
