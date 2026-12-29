# AGENTS.md

Instructions for AI agents (Claude Code, Codex, opencode and the like) working in this repository.

## Read first

- [README.md](README.md): what this is, how to run it, the "Installation" section step by step.
- [docs/](docs/): why everything is built the way it is. Before changing behavior, check whether there is a decision there that you are about to break.

## Record decisions in `docs/`

Any product or UX decision, made together with the user or in the course of the work: **save it to `docs/` in the same change as the code**. If a decision is not written down, the next agent will undo it.

- Product (who it is for, what we promise, what we do not do) → `docs/product.md`
- UX (remote, screens, texts, timings, what the user sees) → `docs/ux.md`
- Technical (why it is built this way, TV limitations, formats) → `docs/architecture.md`
- A new big topic → a new file in `docs/` and a link to it in `docs/README.md`

Format: the **decision** in one line, then *why*. The reason matters more than the description: what exactly was done is visible in the code anyway. If a decision replaces an old one, rewrite the old entry instead of adding a contradicting one. If the user rejected an option, that is a decision too ("we do not do X, because…").

Do not record: implementation details that are visible in the code anyway, debugging history, temporary plans.

## Git

- **Do not push to `main` directly.** Every change goes in its own branch (`feat/...`, `fix/...`) and is merged through a Pull Request: the project has two maintainers, and the other one should see changes before they land.
- One PR, one topic. Decisions for `docs/` go in the same PR as the code.

## Code rules

- Python standard library only. Do not add dependencies, `requirements.txt` or bundlers.
- `web/index.html` runs in the old webOS browser: ES5 only, no libraries.
- A single "watched" rule (credits = where `endcredits.py` found them, else the last `min(90 s, 10%)`) applies in `series.py`, `web/index.html` and the admin page. If you change it in one place, change it everywhere.
- Do not name specific video source sites in code, comments, docs or commits.
- **No player- or site-specific code in the repository.** Anything that knows a particular player or site (its URLs, endpoints, page markup, playlist formats, account cookies) goes into a local source module in `local_sources/` (git-ignored), behind the interface in `docs/sources.md`. The public code and the extension stay generic.
- Everything is in English: interface texts, README, docs, code, comments, docstrings, commit messages and pull requests.

## Data safety

- Never commit `state/` (TV key, IP, progress, logs, downloads) or `inputs/` (videos). Look at `git status` before committing.
- Stop only your own server (`./hplayer stop`), do not touch other people's processes.

## Controlling the TV

- Do not press remote buttons (`tv.py button`) blindly. First check that the browser or the hplayer app is on the screen (`getForegroundAppInfo` = `com.webos.app.browser` or `com.hplayer.app`). On webOS screens OK accepts any dialog: once a firmware update was confirmed this way by accident.
- Do things that change the TV's state (turning it on, opening pages, button presses) only when the user asked for them or knows about them. If they are watching, warn them that playback will be interrupted.

## Verification

Tests: `python3 test_hplayer.py` (access rules, TV discovery; add a case when you touch those) `python3 test_recs.py` (recommendation engine on a fake TMDB / LLM) and `python3 test_grab.py` (downloader: switching to a fresh CDN link). `python3 endcredits.py <file>...` prints where it finds the credits and changes nothing. After changes: `python3 -c "import ast; [ast.parse(open(f).read()) for f in ('server.py','endcredits.py','grab.py','series.py','playlist.py','tv.py')]"`, `node --check ext/*.js`, then restart the server and check it answers: when the Mac app is running, `./hplayer stop` and let the app start it again (a server started from an agent's shell has no macOS "Local Network" permission and gets "No route to host" for the TV); otherwise `./hplayer restart`. Then `curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/`. If you touched `mac-app/`: `mac-app/build.sh` must build without errors. UX on the TV is checked by a human.
