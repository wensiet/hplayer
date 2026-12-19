"""Optional LLM layer over the recommendation engine (recs.py), through OpenRouter.

The engine shortlists ~40 candidates; the model sees the viewer's taste profile (what was watched,
how much, what was dropped or hidden) and picks the row, with a short personal reason for each.
If there is no key, the call fails or the answer does not parse, the engine's own row is used.

Key: env OPENROUTER_API_KEY or state/openrouter_key.txt. Model: env HPLAYER_LLM_MODEL.
What leaves the machine: titles/years of what was watched and of the candidates. Standard library only.
"""

import json
import os
import re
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
    body = json.dumps({"model": model, "temperature": 0.4, "max_tokens": 4000,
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
- Answer with JSON only, no comments: {{"picks": [{{"key": "...", "why": "..."}}]}}"""


def profile_text(seeds, hidden, n=45):
    liked = [s for s in seeds if s["weight"] > 0][:n]
    dropped = [s for s in seeds if s["weight"] < 0][:15]
    lines = ["Watched (by interest, highest first; for series the weight grows with episodes watched):"]
    for s in liked:
        lines.append("- %s (%s, %s) weight %.1f" % (s["title"], s.get("year") or "?", "series" if s["media"] == "tv" else "film", s["weight"]))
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
                    "engine_reason": because, "overview": (r.get("overview") or "")[:220]})
    return json.dumps(out, ensure_ascii=False)


def parse_picks(text, valid):
    """{"picks": [...]} from the model's answer (tolerates code fences / chatter around the JSON)."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return []
    out, seen = [], set()
    for p in data.get("picks") or []:
        k = str(p.get("key") or "")
        if k in valid and k not in seen:
            seen.add(k)
            out.append({"key": k, "why": str(p.get("why") or "").strip()[:140]})
    return out


def rerank(key, seeds, hidden, cands, genre_names, n, films, lang="ru-RU", chat_fn=None):
    """Picks from cands by the LLM: [{key, why}] (possibly fewer than n), plus usage info."""
    system = SYSTEM.format(lang=LANGS.get(lang.split("-")[0], "English"))
    user = (profile_text(seeds, hidden) +
            "\n\nCandidates (JSON):\n" + candidates_text(cands, genre_names) +
            "\n\nChoose %d: about %d films and %d series." % (n, films, n - films))
    text, usage = (chat_fn or chat)(key, system, user)
    return parse_picks(text, {c["key"] for c in cands}), usage
