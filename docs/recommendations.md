# Recommendations

Code: `recs.py` (engine), `llm.py` (optional LLM pick), tests: `test_recs.py`. On the TV: the "You might like" row on the home screen, OK opens the title page (see ux.md): the reason, the overview, Play or Find on sites, More like this, Already watched, Not interested.

## Decisions

- **No ML training: a rule-based hybrid.** TMDB provides the neighbours, our signals set the weights. One household has far too little data to train anything; this engine is understandable, predictable and fits the standard library.
- **Source: TMDB** (free community-built catalogue, needs a key). Wikidata is truly open, but recommendations from it are weak: it has no "watched together" data.
- **Content language is separate from the interface.** The interface is English (see AGENTS.md), but titles, overviews and the LLM's reasons follow `HPLAYER_RECS_LANG` (default `ru-RU`): the library and the imported history are in Russian, and TMDB matches titles best in the language they are written in.
- **What leaves the machine:** titles and years of what was watched (to TMDB, and to the LLM provider if a key is set), and to the LLM also the titles the viewer opened, passed on or looked for on the TV. No identifiers, no timestamps.

## How the score is computed

1. **Weight of what was watched.** Both what was watched in hplayer (progress) and imported history from sites (below). `engagement × recency`, recency = `0.3 + 0.7 × 0.5^(days / 90)`. Fresh counts more, but old taste never drops below 30%: with a plain 60-day half-life, the whole 2024–2025 history counted for nothing.
   - Series: `log2(1 + episodes)`. The log keeps 140 episodes of Family Guy from drowning everything else. In history, "season 3 episode 2" counts as `(3−1)×10 + 2` episodes.
   - **Binge:** a series watched in hplayer counts up to ×1.4 by how eagerly: episodes finished per day over the days it was watched (one a week or slower ×1, three a day or more ×1.4; from 3 episodes). Eight episodes in a weekend say more about taste than eight over half a year, and the viewer is never asked.
   - Film: `0.3 + 0.7 × share watched`; from history it counts as finished.
   - **Watched again** (to the credits, then from the start past a quarter; counted in `progress.json` as `views`): ×1.3 per time, at most twice. Opening a watched title and leaving at once is not a view.
   - **Dropped** is negative, and what it leads to sinks: in hplayer, under 20% of one episode and not back for 3 days (`−0.5`), a film stopped between 20% and 50% and not back for a week (`−0.3`: before, a film given up at a third still counted as a like); in history, a single episode over a month ago (`−0.3`).
   - Watched both here and elsewhere: the stronger signal wins. A rating the viewer gave always beats a signal guessed from watching: a film watched to the end and then rated 2 is a dislike.
   - **Rated elsewhere:** an imported title that carries the viewer's own rating takes its weight from the rating alone: 10 → `1`, 5.5 → `0`, 1 → `−0.5` (a dislike counts half: it says less about taste than a like). No time decay: a rating is a stated opinion, and its date is when it was typed in (often dozens in one evening), not when the film was watched.
2. **Matching to TMDB** by title and year, cached in `state/recs.json`. Renamed or deleted titles drop out of the cache. A title that finds nothing (typed with "е" for "ё") is searched again by its original name when the import has one. Then one seed per TMDB title: a film rated on two sites under two names is merged and the stronger opinion stays, so nothing counts twice.
3. **Candidates:** for every watched title, TMDB "recommendations" (watched together). "similar" (keyword overlap) is used only when there are no recommendations: live it is noise (Terminator → Pokémon 2000, Hellraiser 5).
4. **Score:** `Σ weight / (1 + rank in that list)`, times
   - a genre-profile bonus (up to ×1.5);
   - quality: a Bayesian rating `(v/(v+200))·R + (200/(v+200))·6.5`, divided by 6.5, so 10/10 on 3 votes does not beat a hit;
   - a penalty for looking like "Not interested" (up to −30% by genre overlap).

   Already watched and hidden titles are dropped.
5. **Films and series:** a series watched for 100 episodes outweighs any film, and without a quota films vanish from the row (live: 1 film out of 12 with 80 films in the history). The films' share of the row is the mean of their share by count and by weight. Each group gets MMR on its own, then they are merged by score.
6. **Rating floor:** below 6.5 with 200+ votes is never suggested; viewers clearly did not like it (live, Justice League 6.1 kept coming up).
7. **Variety:** MMR (λ = 0.7): every next card must be good *and* unlike the ones already picked. How many cards one watched title may fill depends on its share of the interest (at least 3): a fixed cap of 3 left a 6-card row when almost everything came from one series.
8. **Cold start:** with fewer than 3 watched titles, this week's TMDB trending fills in.
9. **Feedback:** what the viewer does on the TV moves titles without asking (see "Learned from the remote"). "Not interested" hides the title and slightly lowers look-alikes. "Already watched" (the viewer saw it elsewhere) drops the title with no penalty and keeps it as a positive seed for the next recompute: one title's worth of interest (we know it was watched, not how far for a series), using the TMDB id already in the row, no new search. Whatever gets watched in hplayer becomes a seed on its own.

## Learned from the remote, nothing asked

**The TV reports what the viewer does with the suggestions, and the engine learns from it; there are no questions and no pop-ups.** The user asked for better recommendations "without bothering the user"; "Are you still watching?" was already declined as annoying (product.md). Rating a title is there for the viewer who wants to (see "The viewer's own ratings"), never asked for by a window of its own. The TV sends batches to `POST /api/recs/signal` (allowed from the LAN, like hide / watched), stored per TMDB key in `signals` in `state/recs.json`:

- **Shown, never opened:** a carousel slide or a card the remote focus passed over, counted once a day. After 3 days on the screen it sinks ×0.85 for every further day, down to 40%; never a ban (that is "Not interested"). Why: the same hits stood at the front of the row for weeks. Opening it once stops this: it was seen, not ignored.
- **Opened, left with Back doing nothing:** ×0.85 each time, down to 60%, the title only, not its look-alikes. A mild no: the overview did not sell it.
- **"Find on sites":** a positive seed (0.4 of one title's interest) and ×1.2 in the row: the viewer wants it. It stays in the row, the sites may not have had it. From search results too: looking a title up is intent.
- **Added from the sites:** a positive seed (0.8), out of the row: it is in the library now. Watched later, it becomes an ordinary seed (one per TMDB title, see merge_same).
- **Nothing on the TV changes at once:** the row is recomputed as before (once a day). Cards jumping under the remote would be worse than a day's delay.
- **Forgotten after 60 days untouched**, so a title shown again much later starts fresh.
- **The LLM sees them too**, as part of the profile: what was added, looked for, passed on, and shown for days but never opened, most recent first, up to 15 each. Why: otherwise the model got the same profile every day and named the same titles; this is the freshest intent there is. The prompt says passing on a title is a mild no, not a ban.
- The admin page's "Your taste" lists the same groups.

## More like this

**On the title page, "More like this" asks 2-3 quick questions, then suggests titles along the answers.** The user's idea, seen at Google: on Fargo the model asks what hooked you (black humour, the crime puzzle…) and what format you want now (short episodes, hour-long and slow…). The genre of a title says little; what the viewer liked in it says a lot, and ticking two chips with the remote is not a bother because the viewer asked for it.

- **The questions come from the LLM, for this title:** the first is what hooked them (4-6 options specific to the title, several may be ticked), the second the format (one answer), a third only if it helps. The TV adds "Any" to one-answer questions; "Next" with nothing ticked means no preference. Remembered per title for a month (`like_q` in `state/recs.json`): the same title gets the same questions, and the second time there is no wait.
- **The titles come from the LLM too** (15, with a reason tied to what was ticked), with the taste profile so it does not name what was watched, and each is checked on TMDB like its own titles in the row (exists, the year within one, not watched, not hidden, rating floor). Shown as a list in the right panel; OK opens the title page, Back from it comes back to the list.
- **Without an LLM key, or when it fails or nothing checks out:** no questions, TMDB's "watched together" list for the title. The button is always there.
- **Also for library titles:** the series page and the credits of what has nothing after it (see ux.md). `GET /api/like/lookup` turns the library title into a TMDB one (the engine's cached match, else a search; details cached for a week).
- **The answers teach the taste:** the last 10 ("what hooked them in Fargo: black humour, snowy noir") go into the LLM's profile for the daily row. The viewer told us what they like; forgetting it would be a waste.
- **Cost:** two short LLM calls (~$0.005), only when the viewer presses the button.

## The viewer's own ratings

**A title can be rated on the TV in half stars, kept as 1-10 (`POST /api/recs/rate`, `rated` in `state/recs.json`).** The user asked for it: they wanted to rate what they watch and had nowhere to do it.

- **It beats everything else known about the title:** an imported rating, or what watching it suggested. The weight is the same as for an imported rating (`rating_weight`, no fading). Why: it is the latest thing the viewer said.
- **One answer per title:** a rating takes the title out of "Not interested" and "Already watched" (the API names of the TV's "Seen it, no rating"). A disliked title rated low must not also count as hidden.
- A rated title leaves the suggestions at once and is never suggested again; the weight counts from the next daily recompute.
- **Films also go to the viewer's own account on a film diary site, when a local module can write there** (`rate()` in sources.md). Series stay here (the user's call).
- **A diary entry is made only for a film that was rated and watched here to the credits**, dated by the evening it was watched (up to 5 in the morning counts as the day before). Watched but not rated: nothing is written. Why: the family watches on the same TV, and the diary is public (the user's call).
- **One diary entry per film.** Rated again, only the rating changes. When the site's answer never came, the entry is taken as made and only the rating is sent again: setting a rating twice is harmless, a second entry is not.
- What could not be sent waits and goes later by itself; the admin page says why.

## Later

Titles saved with "Later" on the TV (`POST /api/recs/later`, stored in `later` in `state/recs.json`; the TV sends only the key, the title, year, genres, overview and pictures are TMDB's, fetched by the id) are positive seeds worth 0.6 of a title (fading with time like the others: a wish, not a watch) and are never suggested while saved: they have their own row on Home. "Already watched", "Not interested" and adding from the sites take a title off Later.

## Favourite people

Directors, creators and actors behind several of the most-liked titles; their other works become candidates with the person as the reason ("because of Quentin Tarantino"), next to the "watched together" lists.

- **Credits from TMDB** (`/{media}/{id}?append_to_response=credits`, one call per title, cached for a week): directors of films, creators of series, the first 5 billed actors.
- **A maker counts with the title's weight, an actor with half:** who made a film says more about taste than who played in it. A maker must be behind 2 distinct titles, an actor behind 3.
- **A franchise (a TMDB collection) counts as one title.** Seen live: two Fantastic Four films made six "favourite actors".
- **Films and series are picked apart (up to 100 films, 25 series), nearly all films:** by weight, series (growing with every episode) crowded films out, and recency pushed a director's older films out (live, Tarantino and Scorsese were missing until then).
- **Their works:** what a maker directed or created, or where an actor had a leading part (billed 4th or higher), 50+ votes, most popular first, up to 12. Weighted 0.6 against the lists; one person fills at most 3 cards.
- The LLM sees the favourite people in the profile too.
- Live: Tarantino, Scorsese, DiCaprio, the Russo brothers, Coogler, MacFarlane.

## Watched titles TMDB could not match

A candidate whose title (or original title) equals a watched title, ignoring case, punctuation and ё/е, is never suggested, even when TMDB matched no id for the watched one. Seen live: "Джанго освобожденный" (history, with е) did not match TMDB's "Джанго освобождённый", and the film came back as a recommendation.

## Finish what you started

A row of series from the watch history with episodes left after where the viewer stopped ("Next: S03E04 · 10 episodes left"), most-liked first, up to 10.

- **How much is left comes from TMDB** (`/tv/{id}`: episodes aired per season, up to the last aired one; specials left out), cached for a week like the neighbour lists.
- **Only series watched for a while:** at least 3 episodes. One or two is a taste, not a start, and such a series is already a "dropped" signal.
- **Not series in the library**, watched or not, a subscription included: they have their own "Continue" row, and the history position is older than what was watched in hplayer (seen live: a show finished in hplayer came back at the history's S08E06).
- **Not series rated below neutral, hidden, or marked "Finished it".** On the TV the answers are "Finished it, no rating" (a positive seed, like "Seen it"), the stars, and "Not interested" (hidden).
- Why: the history has many series dropped mid-season that the user would come back to; before, they only fed the taste.

## The LLM pick (`llm.py`)

The engine shortlists 120 candidates (same film quota and variety). The model sees the taste profile (what was watched and how much, what was dropped, what was hidden), picks 18 and writes a reason for each, shown on the TV.

- **Model:** `deepseek/deepseek-v4-pro` through OpenRouter (key in `state/openrouter_key.txt` or `OPENROUTER_API_KEY`, model via `HPLAYER_LLM_MODEL`). The user's choice: this is a matter of taste, and the price difference to flash models is cents a month.
- **Reasoning is off** (`reasoning.enabled = false`). Measured on the real prompt: with reasoning on, V4 Pro spent the whole token budget thinking and returned nothing; `effort: low` and `reasoning.max_tokens` were both ignored by the provider. Without reasoning it answers in ~14 s, and the picks are good.
- **Cost:** ~$0.016 per recompute (~8k input tokens), so about $0.5 a month at one recompute a day.
- **The model also adds titles of its own** (up to 12, "✦ AI pick" on the card), mixed into the row (2nd, 6th, 10th…) on top of the 18 picks, so they do not take their slots. A separate "AI picks" row was tried and rejected by the user: the mixed row read better; what was missing was simply more recommendations (12 → 18 picks, shortlist 40 → 60 → 120). The user asked for it: the engine only sees TMDB's "watched together" lists, the model can bring a director's new film or a cult classic the lists never connect to the history. Every one is checked on TMDB before it is shown: it must exist under that title or original title with the year within one, not be watched, not be hidden, not already be in the row, and pass the rating floor. Unknown titles are dropped and logged. Lookups are remembered for a month (`looked` in `state/recs.json`): the model names the same titles day after day. Live: 12 suggested, 9 passed.
- **Picks from the shortlist are restricted to it:** unknown keys are dropped; if it picks fewer than 18, the engine tops the row up. No key, no network, an unparsable answer: the engine's row stays. Recommendations never break because of the LLM.
- **Live example:** the engine alone gave Black Panther and Doctor Strange 2 (from Marvel); the model chose Better Call Saul, From, Pulp Fiction and Dune: Part Three, each with a reason tied to what the viewer watched.

## The "For you" screen: many rows

**Up to 18 rows, the LLM's themes and the engine's rows taken in turn, about 150 different titles.** The user's call: 4 themes of 8 cards read as "meagre", and they asked to lean on the LLM harder. Before: ~50 titles.

**The LLM's themed rows (up to 10).** The model groups the shortlist into rows with a short title in the content language, like a streaming service's home screen ("Криминальные саги и семейный бизнес", "Аниме с тёмной изнанкой"): moods, eras, countries, makers, plot ideas, not only genres.

- **Mostly shortlist keys, 6–12 per row; each row may bring up to 3 titles of its own**, checked on TMDB like the extras and spread over the row. Unknown keys are dropped; a row left with fewer than 5 is dropped. The model is asked to keep the rows apart from its picks, so the screen does not repeat itself.
- **The model gets today's date**, so one row may be seasonal (December: something for the holidays), only with titles that fit the taste.
- **Cost:** ~$0.04 and ~35 s a recompute (was ~$0.013 and 16 s with 4 rows), about $1.2 a month at one a day. The user accepted it: "do not be afraid to use the LLM".

**The engine's rows** (free, no LLM, from the candidates it has anyway):

- **"Because you watched X"** for the 3 most recently watched of the 15 most liked titles: changes as the viewer watches, and says why at a glance.
- **"More from <maker>" / "With <actor>"** for the 3 strongest favourite people.
- **"New for you":** this year's and last year's titles. New releases have too few "watched together" neighbours to come up, so TMDB `discover` adds the popular new films and series in the 3 favourite genres (a disliked genre never counts), with a small weight and no reason, once a day.
- **"Continue the franchise":** the released parts of TMDB collections the viewer has started and not watched, in release order, 2 per franchise (one more call per collection, cached for a week). Shown from 3 titles.
- **"Hidden gems":** rated 7.3+ by 50–1500 voters.
- **"Best of <genre>"** for the top genres, only when the LLM gave fewer than 3 themes (no key, an error): the screen is not left with one row.

**Repeats:** one title is in 2 rows at most; the engine's rows leave out the main row's titles and show what is not on the screen yet first. The TV leaves out of "You might like" what a themed row already shows, as before. Why: with 18 rows the same hit in five of them looked like a short catalogue.

**Card pictures are TMDB's `w300` backdrops** (cards are 270 px wide): ~200 cards of `w780` would have loaded ~20 MB into the old TV browser.

## Importing history and ratings

`python3 recs.py import <file>...` or `POST /api/recs/history {text}` (from the Mac only). Stored in `state/recs.json`, never in git. Two kinds of file, told apart by their content:

- a watch history page from a site, copied as text: lines like `18-12-2026  Title (2018-2023, …)  1 сезон 4 серия (…)`, everything else is skipped;
- a JSON list of entries: `[{"title": …, "year": …, "media": "movie" | "tv", "rating": 1–10, "date": "YYYY-MM-DD", "original": …}]`, only `title` is required.

**Formats of particular sites stay out of the repository.** Ratings pages and exports differ from site to site and concern one viewer; whoever has them writes a small converter to the JSON list and keeps it next to the data in `state/`. The engine only knows the list.

**All files go in one command**, because an import replaces the one before it: importing a second source alone would drop the first. The command works while the server runs: the server re-reads the state file when another process has changed it (it used to save its older copy over the import).

## Deleting keeps the taste

Deleting a film or a series, in the admin page or on the TV, deletes its progress too (an episode that downloads again keeps it), and with it the fact that it was watched: the engine forgot it and could even suggest it again. So before deleting, the server writes what was watched into the recommendations' kept list (`remember_watched`; stored apart from the imported history, because an import replaces that whole): a series with the number of episodes watched in the library (episodes partly watched count partly), a film if watched at least halfway. If the history already has the title, the bigger count wins. Retention (automatic deletion of watched episodes) is not affected: it deletes files but keeps progress.

## Load

Recomputed at most once a day, in the background, when the TV opens the home screen. TMDB neighbour lists are cached for a week (trimmed to the fields used). Live on 125 titles: the first run made 250 TMDB calls and took ~80 s in the background; a repeat run 0 calls and 0.2 s (plus ~35 s for the LLM and ~20–70 TMDB calls to check its own titles, the new releases and the franchises, once a day). Otherwise the engine costs nothing.

## Access

The TV may read the row (`GET /api/recs`) and give feedback: "Not interested" (`POST /api/recs/hide`) and "Already watched" (`POST /api/recs/watched`). Recompute (`POST /api/recs/refresh`, also the **Recompute now** button in the admin panel) and history import are for the Mac only, like the rest of the management API. The admin panel shows the last result (when, how many, the AI pick's time and cost, or the error) and the counts of hidden / already watched titles.

**What the TV sends is checked, because any device at home may send it:** signals keep a clipped title, a plausible year and a few integer genres, the media type from the key; "More like this" answers are kept for the taste only when they are the questions and options this server got from the LLM for that title (no free text reaches the profile or the prompt); its questions are cached under the id and the title and year the request names, so a request with a wrong title cannot spoil the questions of the real one; "Later" takes only the key and fetches the rest from TMDB. Picture paths must look like TMDB's (`/abc.jpg`) or are dropped: the TV puts them in a CSS `url('…')`.

## Rejected

- A custom classifier or embeddings of overviews: too little data, dependencies, unpredictable.
- Built-in search on specific sites in the public repository: site modules stay local (see AGENTS.md).
- LLM reasoning mode: see above, it returned nothing within any budget we tried.

## On the TV home screen

- **Carousel on top:** the 8 best recommendations, one at a time (backdrop, title, rating, the model's reason), auto-advancing every 8 s; ◀ ▶ step through it, OK opens the details. The user asked for it: one big title at a time reads better than a row of small cards. The row "You might like" below shows the rest, without repeats. A slide change keeps the remote focus on the carousel and does not move the page: the older TV browser drops focus on `innerHTML`, and the next arrow press jumped back to the top.
- **Title page:** see ux.md. "Seen it, no rating" / "Not interested" close it back to the home screen; after a rating the page stays. Either way the card is gone from both the row and the carousel at once.
