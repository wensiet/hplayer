"""Optional LLM layer over the recommendation engine (recs.py), through OpenRouter.

The engine shortlists ~40 candidates; the model sees the viewer's taste profile (what was watched,
how much, what was dropped or hidden) and picks the row, with a short personal reason for each.
It may also suggest a few titles of its own ("extras"): recs.py checks every one against TMDB
(exists, right year, not watched, not hidden, rating floor) before it gets anywhere near the TV.
If there is no key, the call fails or the answer does not parse, the engine's own row is used.

Key: env OPENROUTER_API_KEY or state/openrouter_key.txt. Model: env HPLAYER_LLM_MODEL.
What leaves the machine: titles/years of what was watched and of the candidates. Standard library only.
"""

import json
import os
import re
import time
import urllib.request

URL = "https://openrouter.ai/api/v1/chat/completions"
# DeepSeek V4 Pro: picking by taste (why "Fargo" and "Dark" clicked) is where a stronger model shows;
# once a day it costs ~$0.30 a month. Flash models are ~10x cheaper if the reasons read fine anyway.
MODEL = os.environ.get("HPLAYER_LLM_MODEL", "deepseek/deepseek-v4-pro")


def load_key(state_dir):
    k = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not k:
        try:
            with open(os.path.join(state_dir, "openrouter_key.txt"), encoding="utf-8") as f:
                k = f.read().strip()
        except OSError:
            k = ""
    return k or None


def chat(key, system, user, model=MODEL, timeout=240):
    # No thinking: measured on the real prompt, V4 Pro with reasoning on spent the whole budget thinking and
    # returned nothing (also with effort "low" and a reasoning token cap: both ignored by the provider);
    # with reasoning off it answers in ~13 s for ~$0.004, and the picks are good.
    body = json.dumps({"model": model, "temperature": 0.4, "max_tokens": 12000,
                       "reasoning": {"enabled": False},
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}).encode()
    req = urllib.request.Request(URL, data=body, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json",
        "X-Title": "hplayer"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode("utf-8"))
    text = d["choices"][0]["message"].get("content") or ""
    if not text.strip():
        raise ValueError("empty answer (finish_reason=%s)" % d["choices"][0].get("finish_reason"))
    return text, d.get("usage") or {}


LANGS = {"ru": "Russian", "en": "English", "de": "German", "uk": "Ukrainian"}

SYSTEM = """You pick what to watch next for one viewer (a home cinema).
You get the viewer's taste profile and a list of candidates already shortlisted by a recommendation engine.
Choose the best ones for this viewer and explain each choice in one sentence.

Rules:
- Choose only from the candidates, by their key. Do not invent anything.
- Look beyond genre: directors and actors, tone (dark / light), pace, era, and what the viewer dropped.
- Variety: at most 3 titles from one franchise or of one kind; mix series and films roughly as asked.
- The reason ("why"): in {lang}, up to 90 characters, specific and personal, referring to what the viewer watched.
  Bad: "A great science fiction film". Good: "Villeneuve in the desert again, if Dune clicked".
- Besides the picks, suggest up to {extras} titles of your own that are NOT among the candidates and that
  the viewer has not watched: things the engine cannot see (a director's new film, a cult classic close
  to their taste, a hidden gem). Only real, released titles; give the exact title and year so they can
  be looked up. Same reason rules.
- Also group titles into up to {rows} themed rows, like a streaming service's home screen: each with a
  short, specific title in {lang} (up to 40 characters, e.g. "Crime with dark humour", "Puzzles like Dark"),
  6 to 12 titles each, all different themes: moods, eras, countries, makers, plot ideas, not only genres.
  Mostly candidate keys; rows should mostly use candidates that are not in your picks, so the screen does
  not repeat itself. Each row may also bring up to 3 titles of its own ("own", same rules as the extras:
  real, released, not watched, exact title and year). If the date suggests a season or a holiday, one row
  may be about it, but only with titles that fit the viewer's taste.
- Answer with JSON only, no comments:
  {{"picks": [{{"key": "...", "why": "..."}}],
    "rows": [{{"title": "...", "keys": ["...", "..."],
              "own": [{{"title": "...", "original_title": "...", "year": 2020, "type": "film|series"}}]}}],
    "extras": [{{"title": "...", "original_title": "...", "year": 2020, "type": "film|series", "why": "..."}}]}}"""


def profile_text(seeds, hidden, n=45, people=None):
    liked = [s for s in seeds if s["weight"] > 0][:n]
    dropped = [s for s in seeds if s["weight"] < 0][:15]
    lines = ["Watched (by interest, highest first; for series the weight grows with episodes watched):"]
    for s in liked:
        lines.append("- %s (%s, %s) weight %.1f" % (s["title"], s.get("year") or "?", "series" if s["media"] == "tv" else "film", s["weight"]))
    if people:
        lines.append("Favourite people (behind several of those titles): " + "; ".join(
            "%s (%s: %s)" % (p["name"], "director/creator" if p["role"] == "maker" else "actor", ", ".join(p["titles"][:4]))
            for p in people))
    if dropped:
        lines.append("Started and dropped: " + "; ".join(s["title"] for s in dropped))
    if hidden:
        lines.append("Said \"not interested\": " + "; ".join(h.get("title") or "?" for h in hidden.values()))
    return "\n".join(lines)


def candidates_text(cands, genre_names):
    out = []
    for c in cands:
        r = c["raw"]
        genres = ", ".join(genre_names.get(g, "") for g in c["genres"] if genre_names.get(g))
        because = ", ".join(sorted(c["because"], key=c["because"].get, reverse=True)[:3])
        out.append({"key": c["key"], "title": r.get("name") or r.get("title"),
                    "original": r.get("original_name") or r.get("original_title"),
                    "type": "series" if c["media"] == "tv" else "film",
                    "year": (r.get("first_air_date") or r.get("release_date") or "")[:4],
                    "rating": round(r.get("vote_average") or 0, 1), "genres": genres,
                    "engine_reason": because, "overview": (r.get("overview") or "")[:160]})
    return json.dumps(out, ensure_ascii=False)


def parse_picks(text, valid, max_extras=4):
    """(picks, extras) from the model's answer (tolerates code fences / chatter around the JSON).
    picks: [{key, why}] with keys from `valid` only; extras: [{title, original_title, year, media, why}],
    unchecked: recs.verify_extras looks each one up on TMDB."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return [], []
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return [], []
    out, seen = [], set()
    for p in data.get("picks") or []:
        k = str(p.get("key") or "")
        if k in valid and k not in seen:
            seen.add(k)
            out.append({"key": k, "why": str(p.get("why") or "").strip()[:140]})
    return out, _own(data.get("extras"), max_extras)


def _own(lst, n):
    """The model's own titles (unchecked: recs.verify_extras looks each one up on TMDB)."""
    out = []
    for e in (lst if isinstance(lst, list) else [])[:n]:
        if not isinstance(e, dict) or not str(e.get("title") or "").strip():
            continue
        y = e.get("year")
        out.append({"title": str(e["title"]).strip()[:200], "original_title": str(e.get("original_title") or "").strip()[:200],
                    "year": int(y) if str(y).isdigit() else None,
                    "media": "tv" if str(e.get("type") or "").lower().startswith(("series", "tv", "сериал")) else "movie",
                    "why": str(e.get("why") or "").strip()[:140]})
    return out


def parse_rows(text, valid, max_rows=10, min_items=4, max_items=12, max_own=3):
    """Themed rows from the model's answer: [{title, keys, own}], keys from `valid` only, plus up to
    `max_own` titles of the model's own (unchecked); rows too short (keys and own together) dropped."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        return []
    out = []
    for r in data.get("rows") or []:
        if not isinstance(r, dict):
            continue
        title = str(r.get("title") or "").strip()[:60]
        keys = []
        for k in r.get("keys") or []:
            if str(k) in valid and str(k) not in keys:
                keys.append(str(k))
        own = _own(r.get("own"), max_own)
        if title and len(keys) + len(own) >= min_items:
            out.append({"title": title, "keys": keys[:max_items], "own": own})
        if len(out) >= max_rows:
            break
    return out


def rerank(key, seeds, hidden, cands, genre_names, n, films, lang="ru-RU", extras=4, chat_fn=None, people=None, rows=4,
           today=None):
    """The LLM's choice: (picks from cands [{key, why}], possibly fewer than n; its own unchecked
    suggestions [{title, original_title, year, media, why}]; themed rows [{title, keys, own}]; usage info)."""
    system = SYSTEM.format(lang=LANGS.get(lang.split("-")[0], "English"), extras=extras, rows=rows)
    user = ("Today is %s.\n\n" % (today or time.strftime("%Y-%m-%d")) + profile_text(seeds, hidden, people=people) +
            "\n\nCandidates (JSON):\n" + candidates_text(cands, genre_names) +
            "\n\nChoose %d: about %d films and %d series." % (n, films, n - films))
    text, usage = (chat_fn or chat)(key, system, user)
    valid = {c["key"] for c in cands}
    picks, own = parse_picks(text, valid, extras)
    return picks, own, parse_rows(text, valid, rows), usage
