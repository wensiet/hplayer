"""Recommendation engine on a fake TMDB. Run: python3 test_recs.py"""

import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import recs  # noqa: E402

DAY = 86400
NOW = time.time()
ANIM, COMEDY, SCIFI, DRAMA, CRIME = 16, 35, 10765, 18, 80


def show(i, name, genres, votes=5000, rating=8.0, year="2015"):
    return {"id": i, "name": name, "genre_ids": genres, "vote_count": votes, "vote_average": rating,
            "first_air_date": year + "-01-01", "popularity": votes / 10, "overview": name + " overview",
            "poster_path": "/p%d.jpg" % i}


CATALOG = {
    "Рик и Морти": show(60625, "Рик и Морти", [ANIM, COMEDY, SCIFI]),
    "Во все тяжкие": show(1396, "Во все тяжкие", [DRAMA, CRIME]),
    "Скучный сериал": show(500, "Скучный сериал", [DRAMA], votes=300, rating=6.0),
    "Хороший новый": show(4242, "Хороший новый", [DRAMA, CRIME], year="2019"),
}
LISTS = {
    60625: {"recommendations": [show(615, "Футурама", [ANIM, COMEDY, SCIFI]), show(61222, "Конь БоДжек", [ANIM, COMEDY, DRAMA]),
                                show(73021, "Разочарование", [ANIM, COMEDY]), show(1434, "Гриффины", [ANIM, COMEDY]),
                                show(2190, "Южный парк", [ANIM, COMEDY]), show(456, "Симпсоны", [ANIM, COMEDY])],
            "similar": [show(615, "Футурама", [ANIM, COMEDY, SCIFI]), show(9999, "Непонятный мульт", [ANIM], votes=3, rating=10)]},
    1396: {"recommendations": [show(60059, "Лучше звоните Солу", [DRAMA, CRIME]), show(1408, "Доктор Хаус", [DRAMA])],
           "similar": [show(46648, "Настоящий детектив", [DRAMA, CRIME])]},
    500: {"recommendations": [show(501, "Ещё скучнее", [DRAMA])], "similar": []},
}


class FakeTMDB:
    def __init__(self):
        self.calls = 0

    def get(self, path, **params):
        self.calls += 1
        if path.startswith("/search/"):
            r = CATALOG.get(params["query"])
            return {"results": [r] if r else []}
        if path.startswith("/genre/"):
            return {"genres": [{"id": ANIM, "name": "Мультфильм"}, {"id": COMEDY, "name": "Комедия"},
                               {"id": DRAMA, "name": "Драма"}, {"id": CRIME, "name": "Криминал"}]}
        if path == "/trending/all/week":
            return {"results": [dict(show(777, "Хит недели", [DRAMA]), media_type="tv")]}
        _, _media, i, kind = path.split("/")
        return {"results": LISTS.get(int(i), {}).get(kind, [])}


def ep(series, s, e):
    return {"id": "%s/%s.S%02dE%02d.mp4" % (series, series, s, e), "series": series, "title": "Серия %d" % e}


def watched(at):
    return {"position": 1300, "duration": 1300, "updated": at}


class RecsTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("OPENROUTER_API_KEY", None)    # never call a real LLM from tests
        self.dir = tempfile.mkdtemp()
        self.items = [ep("Рик и Морти", 9, e) for e in range(1, 7)] + \
                     [ep("Во все тяжкие", 1, e) for e in range(1, 4)] + [ep("Скучный сериал", 1, 1)]
        self.progress = {self.items[i]["id"]: watched(NOW - i * 3600) for i in range(5)}      # 5 eps of R&M
        self.progress[self.items[6]["id"]] = watched(NOW - 200 * DAY)                         # BB, long ago
        self.progress[self.items[9]["id"]] = {"position": 30, "duration": 1300, "updated": NOW - 10 * DAY}  # dropped

    def run_engine(self, hidden=None):
        r = recs.Recs(self.dir)
        if hidden:
            r.data["hidden"] = hidden
        return r, r.compute(self.items, self.progress, api=FakeTMDB())

    def test_seeds(self):
        seeds = {s["title"]: s for s in recs.seeds_from(self.items, self.progress, now=NOW)}
        self.assertGreater(seeds["Рик и Морти"]["weight"], seeds["Во все тяжкие"]["weight"])   # more and fresher
        self.assertLess(seeds["Скучный сериал"]["weight"], 0)                                 # abandoned

    def test_ranking(self):
        _, out = self.run_engine()
        titles = [i["title"] for i in out]
        self.assertEqual(titles[0], "Футурама")              # recommended twice by the strongest seed
        self.assertNotIn("Рик и Морти", titles)              # already watched
        self.assertNotIn("Ещё скучнее", titles)              # only an abandoned seed leads there
        self.assertIn("Лучше звоните Солу", titles)          # the second seed still gets a say
        self.assertIn("Рик и Морти", out[0]["because"])

    def test_quality_beats_tiny_vote_count(self):
        hit = {"vote_count": 5000, "vote_average": 8.0}
        tiny = {"vote_count": 3, "vote_average": 10.0}
        self.assertGreater(recs._quality(hit), recs._quality(tiny))     # 10/10 on 3 votes is not a hit

    def test_per_seed_cap(self):
        seeds = [{"title": "A", "weight": 9.0}, {"title": "B", "weight": 1.0}, {"title": "C", "weight": -0.5}]
        caps = recs.seed_caps(seeds, n=12)
        self.assertEqual(caps["B"], recs.PER_SEED)          # a small seed still gets the floor
        self.assertGreater(caps["A"], recs.PER_SEED)        # the main interest may fill most of the row
        self.assertNotIn("C", caps)

    def test_similar_only_as_fallback(self):
        api = FakeTMDB()
        recs.Recs(self.dir).compute(self.items, self.progress, api=api)
        _, out = self.run_engine()
        self.assertNotIn("Непонятный мульт", [i["title"] for i in out])   # came only from "similar"

    def test_hide(self):
        r, out = self.run_engine()
        r.hide(out[0]["key"])
        self.assertNotIn(out[0]["key"], [i["key"] for i in r.status()["items"]])
        _, again = self.run_engine(hidden=r.data["hidden"])
        self.assertNotIn(out[0]["key"], [i["key"] for i in again])

    def test_already_watched(self):
        r, out = self.run_engine()
        target = next(i for i in out if i["title"] == "Футурама")
        self.assertTrue(r.watched(target["key"]))
        self.assertNotIn(target["key"], [i["key"] for i in r.status()["items"]])
        self.assertFalse(r.watched(target["key"]))                      # already gone: nothing to mark
        self.assertNotIn(target["key"], r.data["hidden"])               # liked, not "not interested"
        self.assertEqual(r.status()["watched"], 1)                      # shown in the admin panel
        self.assertFalse(r.status()["running"])
        seen = {}

        def fake_chat(key, system, user):
            seen["user"] = user
            return json.dumps({"picks": [{"key": "tv:60059", "why": "Сол"}], "extras": []}), {}

        again = recs.Recs(self.dir).compute(self.items, self.progress, api=FakeTMDB(), chat_fn=fake_chat)
        self.assertNotIn(target["key"], [i["key"] for i in again])      # not back in the row
        self.assertIn("Футурама", seen["user"].split("Started and dropped")[0])   # now a watched seed

    def test_marked_seed_has_a_known_match(self):
        seeds = recs.marked_seeds({"tv:615": {"title": "Футурама", "year": 1999, "media": "tv", "tmdb": 615,
                                              "genres": [ANIM], "at": NOW - 30 * DAY}}, now=NOW)
        self.assertEqual(seeds[0]["match"]["id"], 615)                  # no TMDB search needed
        self.assertGreater(seeds[0]["weight"], 0)                       # a positive signal

    def test_cold_start(self):
        self.progress = {self.items[0]["id"]: watched(NOW)}
        _, out = self.run_engine()
        self.assertIn("Хит недели", [i["title"] for i in out])

    def test_parse_history(self):
        text = """Дата    Название    Последняя информация
вчера    Рик и Морти (2013 - ...)    8 сезон 6 серия (Сыендук)
смотреть ещё 4 серии в 8 сезоне
18-12-2026    Терминатор: Да придёт спаситель (2009)    Дубляж
30-10-2026    Побег / Побег из тюрьмы (2005-2009, проект завершен)    2 сезон 17 серия (Дубляж)
10-06-2025    Астартес (2018-2020, проект завершен)    1 сезон 1-5 серия (HDrezka Studio)
27-07-2026    ДМБ (2000)
"""
        e = {x["title"]: x for x in recs.parse_history(text, now=NOW)}
        self.assertEqual(set(e), {"Рик и Морти", "Терминатор: Да придёт спаситель", "Побег", "Астартес", "ДМБ"})
        self.assertEqual((e["Рик и Морти"]["media"], e["Рик и Морти"]["season"], e["Рик и Морти"]["episode"]), ("tv", 8, 6))
        self.assertEqual(e["Терминатор: Да придёт спаситель"]["media"], "movie")
        self.assertEqual(e["Астартес"]["episode"], 5)
        self.assertEqual(e["Побег"]["year"], 2005)

    def test_history_seeds(self):
        hist = [{"title": "Во все тяжкие", "year": 2008, "media": "tv", "season": 5, "episode": 6, "at": NOW - 100 * DAY},
                {"title": "Эйфория", "year": 2019, "media": "tv", "season": 1, "episode": 1, "at": NOW - 40 * DAY},
                {"title": "Семь", "year": 1995, "media": "movie", "season": None, "episode": None, "at": NOW - 700 * DAY}]
        seeds = {s["title"]: s for s in recs.seeds_from(self.items, self.progress, now=NOW, history=hist)}
        self.assertGreater(seeds["Во все тяжкие"]["weight"], 1.0)       # history beats the stale library entry
        self.assertLess(seeds["Эйфория"]["weight"], 0)                  # one episode, a month ago: dropped
        self.assertGreaterEqual(seeds["Семь"]["weight"], recs.RECENCY_FLOOR)   # old taste still counts

    RATED = json.dumps([
        {"title": "Гладиатор", "year": 2000, "rating": 7, "date": "2025-02-01", "original": "Gladiator"},
        {"title": "Шерлок", "year": "2010", "media": "tv", "rating": 10, "date": "2025-02-02"},
        {"title": "Без оценки", "rating": 77},
        {"year": 1999}, "junk"], ensure_ascii=False)

    def test_parse_import_json(self):
        got = recs.parse_import(self.RATED)
        self.assertEqual([(h["title"], h["year"], h["media"], h["rating"], h["original"]) for h in got],
                         [("Гладиатор", 2000, "movie", 7.0, "Gladiator"), ("Шерлок", 2010, "tv", 10.0, None),
                          ("Без оценки", None, "movie", None, None)])
        self.assertEqual(time.strftime("%Y-%m-%d", time.localtime(got[0]["at"])), "2025-02-01")
        self.assertEqual(len(recs.parse_import("18-12-2026\tНаследники (2018-2023, проект завершен)\t1 сезон 4 серия")), 1)

    def test_match_falls_back_to_the_original_title(self):
        class Api:
            def get(self, path, **params):   # like TMDB: nothing for a title typed with "е" for "ё"
                return {"results": [{"id": 7, "title": "Зелёная книга", "original_title": "Green Book"}]
                        if params["query"] == "Green Book" else []}
        seed = {"key": "movie:зеленая книга", "title": "Зеленая книга", "year": 2018, "media": "movie", "original": "Green Book"}
        self.assertEqual(recs.match(Api(), seed, {})["id"], 7)

    def test_rating_sets_the_weight_and_does_not_fade(self):
        old = NOW - 900 * DAY
        hist = [{"title": "Любимый", "year": 2000, "media": "movie", "rating": 10, "at": old},
                {"title": "Так себе", "year": 2001, "media": "movie", "rating": 6, "at": old},
                {"title": "Плохой", "year": 2002, "media": "movie", "rating": 1, "at": old}]
        w = {s["title"]: s["weight"] for s in recs.seeds_from([], {}, now=NOW, history=hist)}
        self.assertEqual(w["Любимый"], 1.0)                       # no time decay on a stated opinion
        self.assertTrue(0 < w["Так себе"] < 0.2)
        self.assertEqual(w["Плохой"], -0.5)

    def test_a_rating_beats_what_watching_suggested(self):
        items = [{"id": "Плохой.mp4", "title": "Плохой", "year": 2002}]
        progress = {"Плохой.mp4": {"position": 5990, "duration": 6000, "updated": NOW}}     # watched to the end, today
        hist = [{"title": "Плохой", "year": 2002, "media": "movie", "rating": 1, "at": NOW - 300 * DAY}]
        seeds = recs.seeds_from(items, progress, now=NOW, history=hist)
        self.assertEqual([(s["title"], s["weight"]) for s in seeds], [("Плохой", -0.5)])
        m = {"id": 9, "media": "movie", "title": "Плохой", "genres": []}
        same = [{"key": "movie:bad", "weight": 1.0, "match": m}, {"key": "movie:плохой", "weight": -0.5, "rated": True, "match": dict(m)}]
        self.assertEqual([s["key"] for s in recs.merge_same(same)], ["movie:плохой"])

    def test_same_title_under_two_names_counts_once(self):
        m = {"id": 550, "media": "movie", "title": "Бойцовский клуб", "genres": []}
        seeds = [{"key": "movie:бойцовский клуб", "weight": 0.78, "match": m},
                 {"key": "movie:fight club", "weight": 1.0, "match": dict(m)},
                 {"key": "movie:unmatched a", "weight": 0.5, "match": None},
                 {"key": "movie:unmatched b", "weight": 0.5, "match": None}]
        self.assertEqual([s["key"] for s in recs.merge_same(seeds)], ["movie:fight club", "movie:unmatched a", "movie:unmatched b"])

    def test_import_from_another_process_is_not_lost(self):
        with tempfile.TemporaryDirectory() as d:
            server = recs.Recs(d)
            recs.Recs(d).import_history(recs.parse_import(self.RATED))   # python3 recs.py import ...
            server.status()                                                    # the TV asks for the row
            server.hide("tv:whatever")                                         # ... and the server saves
            self.assertEqual(len(recs.Recs(d).data["history"]), 3)

    def test_media_quota(self):
        seeds = [{"media": "tv", "weight": 7.0}] * 4 + [{"media": "movie", "weight": 0.8}] * 8
        k = recs.media_quota(seeds, n=12)
        self.assertTrue(3 <= k <= 6, k)        # films get a fair share even though series weigh more
        self.assertEqual(recs.media_quota([{"media": "tv", "weight": 1.0}], n=12), 0)

    def test_llm_picks_and_why(self):
        seen = {}

        def fake_chat(key, system, user):
            seen["user"] = user
            return ('```json\n{"picks": [{"key": "tv:60059", "why": "Тот же мир, что «Во все тяжкие»"},'
                    ' {"key": "tv:999999", "why": "выдумано"}, {"key": "tv:615", "why": "Ещё безумнее"}]}\n```',
                    {"cost": 0.001})
        r = recs.Recs(self.dir)
        out = r.compute(self.items, self.progress, api=FakeTMDB(), chat_fn=fake_chat)
        self.assertEqual([i["title"] for i in out[:2]], ["Лучше звоните Солу", "Футурама"])   # LLM order
        self.assertEqual(out[0]["why"], "Тот же мир, что «Во все тяжкие»")
        self.assertNotIn("tv:999999", [i["key"] for i in out])         # invented keys are dropped
        self.assertGreater(len(out), 2)                                 # the engine tops up the row
        self.assertIn("Рик и Морти", seen["user"])                      # the profile went to the model
        self.assertIn("Скучный сериал", seen["user"].split("dropped")[1])  # and what was dropped
        self.assertEqual(r.status()["llm"]["picked"], 2)

    def test_llm_own_titles_are_checked(self):
        def fake_chat(key, system, user):
            return (json.dumps({"picks": [{"key": "tv:60059", "why": "Сол"}], "extras": [
                {"title": "Хороший новый", "year": 2019, "type": "series", "why": "Свежая находка"},     # real
                {"title": "Фильм, которого нет", "year": 2021, "type": "film", "why": "выдумка"},       # invented
                {"title": "Во все тяжкие", "year": 2008, "type": "series", "why": "уже смотрел"},       # watched
                {"title": "Хороший новый", "year": 1990, "type": "series", "why": "не тот год"}]}),    # wrong year
                    {})
        r = recs.Recs(self.dir)
        out = r.compute(self.items, self.progress, api=FakeTMDB(), chat_fn=fake_chat)
        own = [i for i in out if i["source"] == "llm"]
        self.assertEqual([i["title"] for i in own], ["Хороший новый"])
        self.assertEqual(own[0]["why"], "Свежая находка")
        self.assertEqual(out[0]["title"], "Лучше звоните Солу")       # picks first, its own titles mixed in
        self.assertEqual(out[1]["title"], "Хороший новый")
        self.assertEqual(len([i for i in out if i["source"] != "llm"]), len(set(i["key"] for i in out)) - 1)
        self.assertNotIn("Фильм, которого нет", [i["title"] for i in out])
        self.assertEqual(r.status()["llm"]["own"], 1)

    def test_llm_failure_falls_back(self):
        def broken(key, system, user):
            raise OSError("network down")
        out = recs.Recs(self.dir).compute(self.items, self.progress, api=FakeTMDB(), chat_fn=broken)
        self.assertEqual(out[0]["title"], "Футурама")                   # the engine's own row

    def test_remember_deleted(self):
        r = recs.Recs(self.dir)
        r.remember([{"title": "Удалённый сериал", "year": 2020, "media": "tv", "episodes": 8, "at": NOW},
                    {"title": "Удалённый фильм", "year": 2011, "media": "movie", "episodes": None, "at": NOW}])
        r.remember([{"title": "Удалённый сериал", "year": 2020, "media": "tv", "episodes": 3, "at": NOW}])  # fewer: kept 8
        hist = {h["title"]: h for h in r.data["kept"]}
        self.assertEqual(len(r.data["kept"]), 2)
        self.assertEqual(hist["Удалённый сериал"]["episodes"], 8)
        r.import_history([])                                                              # an import does not wipe it
        self.assertEqual(len(r.data["kept"]), 2)
        seeds = {x["title"]: x for x in recs.seeds_from([], {}, now=NOW, history=r.data["kept"])}
        self.assertAlmostEqual(seeds["Удалённый сериал"]["weight"], 3.17, places=2)     # log2(1 + 8)
        self.assertGreater(seeds["Удалённый фильм"]["weight"], 0)
        again = recs.Recs(self.dir)                                                       # survives a restart
        self.assertEqual(len(again.data["kept"]), 2)

    def test_no_key(self):
        os.environ.pop("TMDB_API_KEY", None)
        with self.assertRaises(recs.NoKey):
            recs.Recs(self.dir).compute(self.items, self.progress)


if __name__ == "__main__":
    unittest.main()
