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


def profile_text(seeds, hidden, n=45, people=None, actions=None):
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
    if actions:   # what the viewer did with earlier suggestions on the TV (recs.signal_profile)
        lines.append("On the TV, with earlier suggestions (fresh intent; passing on a title is a mild no, not a ban):")
        for label, titles in actions:
            lines.append("- %s: %s" % (label, "; ".join(titles)))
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
           today=None, actions=None):
    """The LLM's choice: (picks from cands [{key, why}], possibly fewer than n; its own unchecked
    suggestions [{title, original_title, year, media, why}]; themed rows [{title, keys, own}]; usage info)."""
    system = SYSTEM.format(lang=LANGS.get(lang.split("-")[0], "English"), extras=extras, rows=rows)
    user = ("Today is %s.\n\n" % (today or time.strftime("%Y-%m-%d")) + profile_text(seeds, hidden, people=people, actions=actions) +
            "\n\nCandidates (JSON):\n" + candidates_text(cands, genre_names) +
            "\n\nChoose %d: about %d films and %d series." % (n, films, n - films))
    text, usage = (chat_fn or chat)(key, system, user)
    valid = {c["key"] for c in cands}
    picks, own = parse_picks(text, valid, extras)
    return picks, own, parse_rows(text, valid, rows), usage


# ------------------------------------------------------------------ "More like this" (the TV's title page)

LIKE_Q_SYSTEM = """A viewer on a TV pressed "More like this" on one title. Before suggesting anything, ask them
2 or 3 quick questions they answer with the remote by ticking options, so the suggestions follow what they
actually liked in it.

Rules:
- The first question: what hooked them in this title. 4 to 6 options specific to THIS title: its tone,
  humour, themes, setting, makers, way of telling the story (for Fargo: "Black humour", "A crime puzzle",
  "Small-town snow noir", "Odd, vivid characters", "A new story every season"). Several may be ticked.
- The second: the format they want now (for a series: short episodes / hour-long and slow / a short
  miniseries / a film instead; for a film: a film or a series, length, era). One answer.
- A third only if it really helps (era, country, how dark), one answer.
- In {lang}. A question up to 50 characters, an option up to 28. No "Other" or "Any" option: the TV adds it.
- Answer with JSON only: {{"questions": [{{"q": "...", "multi": true, "options": ["...", "..."]}}]}}"""

LIKE_SYSTEM = """You suggest titles like one the viewer pressed "More like this" on, along what they said
they liked in it and the format they want now.

Rules:
- Only real, released titles; give the exact title, the original title and the year so they can be looked up.
- Not anything the viewer watched (their profile is below) and not the title itself.
- Follow the answers first: what hooked them matters more than the genre; respect the format they asked for.
- Variety: different makers and decades where it fits; at most 2 from one franchise.
- The reason ("why"): in {lang}, up to 90 characters, tied to what they ticked ("the same snowy black humour").
- Answer with JSON only: {{"titles": [{{"title": "...", "original_title": "...", "year": 2020,
  "type": "film|series", "why": "..."}}]}}"""


def _about(item):
    return "%s (%s, %s%s)%s" % (item.get("title"), item.get("year") or "?", "series" if item.get("media") == "tv" else "film",
                               ", original: " + item["original_title"] if item.get("original_title") and
                               item["original_title"] != item.get("title") else "",
                               "\nOverview: " + item["overview"][:400] if item.get("overview") else "")


def parse_questions(text, n=3):
    """[{q, multi, options}] from the model's answer; questions with fewer than 2 options dropped."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        return []
    out = []
    for q in data.get("questions") or []:
        if not isinstance(q, dict) or not str(q.get("q") or "").strip():
            continue
        opts = []
        for o in q.get("options") or []:
            o = str(o).strip()[:40]
            if o and o not in opts:
                opts.append(o)
        if len(opts) >= 2:
            out.append({"q": str(q["q"]).strip()[:80], "multi": bool(q.get("multi")), "options": opts[:6]})
    return out[:n]


def like_questions(key, item, lang="ru-RU", chat_fn=None):
    """The questions to ask before "More like this": ([{q, multi, options}], usage)."""
    system = LIKE_Q_SYSTEM.format(lang=LANGS.get(lang.split("-")[0], "English"))
    text, usage = (chat_fn or chat)(key, system, "The title: " + _about(item))
    return parse_questions(text), usage


def like_titles(key, item, answers, profile, n=15, lang="ru-RU", chat_fn=None):
    """Titles like `item` along the viewer's answers ([{q, picked: [...]}]): unchecked
    [{title, original_title, year, media, why}] (recs.verify_extras looks each one up), usage."""
    system = LIKE_SYSTEM.format(lang=LANGS.get(lang.split("-")[0], "English"))
    said = "\n".join("- %s %s" % (a.get("q"), "; ".join(a.get("picked") or []) or "(no preference)") for a in answers or [])
    user = ("More like: " + _about(item) + "\n\nTheir answers:\n" + (said or "- (skipped the questions)") +
            "\n\n" + profile + "\n\nSuggest %d." % n)
    text, usage = (chat_fn or chat)(key, system, user)
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except ValueError:
        data = {}
    return _own(data.get("titles"), n + 5), usage
