<p align="center">
  <img src="docs/assets/social-preview.png" alt="hplayer: a home cinema for your smart TV" width="100%">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.9%2B-3776ab?logo=python&logoColor=white" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/dependencies-none-f2b84b" alt="No dependencies">
  <img src="https://img.shields.io/badge/server-macOS-555?logo=apple&logoColor=white" alt="macOS">
  <img src="https://img.shields.io/badge/TV-LG%20webOS%20%C2%B7%20Samsung%20Tizen-a50034" alt="LG webOS, Samsung Tizen">
  <img src="https://img.shields.io/badge/extension-Chrome%20%C2%B7%20Firefox-4285f4" alt="Chrome, Firefox">
</p>

# hplayer

A home player for the TV: the Mac serves MP4 over HTTP, the TV downloads ahead and buffers (unlike AirPlay, nothing is real-time).
Python standard library only, nothing to install.

Requirements: macOS, Python 3.9+, an LG webOS or Samsung Tizen TV on the same network (for `./hplayer tv`). Chrome or Firefox is only needed for the extension.

> [!IMPORTANT]
> **Disclaimer.** hplayer is just a home media player: it plays videos on your TV from your own computer. It does not host, index, search for or provide any content, and it contains no code for any particular website or streaming service. **Piracy and unlicensed content are strongly condemned.** Use hplayer only with media you own or are licensed to watch, and follow the terms of the services you use. You alone are responsible for what you play and download with it; the authors accept no liability for misuse.

## What it does

- **Plays on the TV's own browser.** No app store, no casting: the TV opens a page served by your Mac and buffers ahead, so Wi-Fi hiccups do not stop the picture.
- **Made for the remote.** Arrow-key navigation, ±10 s / ±1 min seeking, audio tracks and subtitles on the colour keys, "next episode" when the credits start, fullscreen by itself.
- **Watch while it downloads.** The browser extension hands over the video a site's player is playing; the server downloads it in one long stream from where the TV is reading, so playback starts in seconds and seeking forward works. With a local source module for the player, series show up whole and download lazily, episode by episode.
- **Fixes TV-hostile files on the fly.** Huge `moov` boxes and many audio tracks are rewritten into a virtual file the TV can open; nothing on disk changes.
- **Turns the TV on for you.** Wake-on-LAN, screen-on, fullscreen, and a spare remote button that opens hplayer where you left off.
- **Recommends what to watch next.** A rule-based engine over TMDB, your watch history and ratings; optionally an LLM picks the row, explains each choice and adds finds of its own.
- **Tells you about new episodes.** Series are checked every few hours: a new episode of one you watch gets its own row on the home screen and a notification on the Mac, and downloads ahead if you are caught up. Until then the series shows when it airs (needs the TMDB key).
- **Cleans up after itself.** Watched episodes are removed after a while; whatever you watched still shapes the recommendations.

## How it works

```mermaid
flowchart LR
  ext["Browser extension<br/>(catches the video link)"] --> srv
  subgraph mac["Your Mac"]
    srv["hplayer server<br/>Python stdlib"] --- lib[("inputs/<br/>library")]
  end
  srv -- "HTTP + Range" --> tv["TV browser<br/>LG webOS · Samsung Tizen"]
  srv -- "webOS / Tizen API<br/>wake, open, keys" --> tv
  cdn["Video CDN"] -- "one stream from where the TV reads" --> srv
  srv -. "titles only" .-> tmdb["TMDB<br/>+ optional LLM"]
```

## Installation (instructions for Claude Code / another agent)

If you were asked to "set up hplayer", go step by step and report after each step:

1. **Check the environment.** `python3 --version` (needs ≥ 3.9), `uname` = `Darwin`. There are no dependencies, `pip install` is not needed.
2. **Make the CLI executable:** `chmod +x hplayer`.
3. **Start it in the background:** `./hplayer start`, then `./hplayer status`. It prints the address for the TV (`http://<IP>:8080`) and for the admin page. Port taken? `HPLAYER_PORT=8090 ./hplayer start`. Videos are somewhere else? `HPLAYER_INPUTS=/path/to/videos`.
4. **Check that the server responds:** `curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/` should return `200`. If not, look at `state/server.log`.
5. **Pair the TV** (needs a person with the remote): the TV is on and on the same network → `./hplayer tv pair` → the person confirms the request on the screen. The key is saved to `state/tv.json`. If the TV is not found: ask the person to give the terminal "Local Network" access (System Settings → Privacy & Security → Local Network) and try again.
6. **Open the player on the TV:** `./hplayer tv`.
7. **Chrome extension** (optional, done by a person): `chrome://extensions` → "Developer mode" → "Load unpacked" → the `ext/` folder. If the server is not at `localhost:8080`, change the address in the extension popup.
8. **Videos:** put files into `inputs/` (format below) or upload them through the admin page.

What an agent needs to know (details in [AGENTS.md](AGENTS.md), decisions in [docs/](docs/)):
- `state/` and `inputs/` stay out of git: they hold the TV key, progress, downloads and the videos themselves. Do not commit anything from there.
- Stop only your own: `./hplayer stop`. Do not touch other servers' processes.
- The code has no dependencies, and that is a deliberate decision. Do not add `requirements.txt` or third-party packages.
- Modules: `server.py` (HTTP, library, streaming with Range), `grab.py` (resumable MP4 download in chunks), `playlist.py` (registry of local video source modules, see [docs/sources.md](docs/sources.md)), `series.py` (series with lazy download), `endcredits.py` + `endcredits.swift` (finds where the credits start), `tv.py` (TV control: one interface, LG and Samsung connectors), `web/` (the TV player and the admin page), `ext/` (the Chrome extension).

## Running

Nothing gets installed, everything lives in this folder:

    ./hplayer             # in the terminal, Ctrl+C to stop
    ./hplayer start|stop|restart|status|logs
    ./hplayer admin       # open the admin page on the Mac
    ./hplayer tv          # open the player in the TV browser (LG or Samsung)
    ./hplayer tv pair     # once: pair the TV (confirm with the remote), key in state/tv.json
    ./hplayer tv on       # turn on the TV over the network (Wake-on-LAN) or turn a switched-off screen back on
    ./hplayer tv install-app [passphrase]   # LG: install the hplayer app (Developer Mode, see below)
    python3 tv.py button HOME   # press a remote button (HOME, BACK, ENTER, UP, BLUE, ...)

The Mac does not go to sleep while hplayer is open on the TV or something is downloading, and for 15 minutes after that. Asleep, it does not answer the TV: wake it first, or put `HPLAYER_AWAKE=always` into `state/env` to keep it awake as long as the server runs. The port is set with `HPLAYER_PORT`, the folder with `HPLAYER_INPUTS`. If you open the server by a name like `nas.home.arpa`, add it to `HPLAYER_HOSTS` (comma-separated), otherwise you get a 403.

- **TV:** open `http://<Mac IP>:8080` in the LG browser (`./hplayer status` prints it) and bookmark it.
- **Admin page:** `http://localhost:8080/admin`: drag&drop upload, metadata, posters, subtitles, bulk episode numbering, deletion, "▶ On TV", a remote, and a Recommendations panel with a "Recompute now" button.

The TV is found on the network automatically (SSDP). The terminal needs the "Local Network" permission in the macOS privacy settings.
If the TV has changed its IP, delete `state/tv.json`.

**The Rakuten TV button on the remote opens hplayer** at the episode where you stopped (while the server is running). Another app: `HPLAYER_TV_BUTTON_APP=<id>`, to turn it off: `HPLAYER_TV_BUTTON_APP=`.

**LG: the hplayer app (recommended).** In the LG browser the remote's arrows move a pointer instead of the focus. The app fixes that: arrows and OK work as in any TV app, no browser bar. It is installed through LG's Developer Mode (needs a person with the remote, once):

1. Create a free account at developer.lge.com. On the TV, install the **Developer Mode** app from the LG Content Store, open it, sign in, turn **Dev Mode Status** on (the TV restarts), open it again and turn **Key Server** on. Note the passphrase it shows.
2. `./hplayer tv install-app <passphrase>`: builds the app for this Mac's address and installs it. The TV's key is saved to `state/webos_rsa`, so later reinstalls need no passphrase: `./hplayer tv install-app`.

From then on `./hplayer tv`, "▶ On TV" and the Rakuten button open the app instead of the browser. Developer Mode switches itself off after 50 h unless extended: the running server extends it once a day (by hand: `python3 tv.py devmode`). Reinstall when the Mac's IP or the port changes.

**Turning on the TV from the Mac.** "▶ On TV" and "Open the player on the TV" turn on a switched-off TV by themselves. For this, enable "Turn on via Wi-Fi" ("Mobile TV On") on the TV once: Settings → General → Devices → TV Management (on older webOS: Settings → General → External Devices). On a Samsung: Settings → All Settings → Connection → Network → Expert Settings → "Power On with Mobile". Without it a Samsung can be woken only for a short while after it went to sleep, while it still answers on the network. The TV's MAC address is remembered on the first connection, while the TV is on.

## Samsung TVs, Firefox, settings

- **Settings file.** Put `KEY=value` lines into `state/env` (for example `HPLAYER_PORT=8090`) and every `./hplayer` command uses them.
- **Ratings.** Rate a film at its credits or on its title page (half stars). To send film ratings to an account of yours too, put a module with `rate()` into `local_sources/` (see [docs/sources.md](docs/sources.md)) and its name into `HPLAYER_RATE_WITH`; it needs the browser extension 1.4 and you signed in there.
- **Samsung.** `./hplayer tv pair` works the same way: allow "hplayer" on the TV screen. Newer Samsung TVs cannot be told which page to open, `./hplayer tv` only brings their browser up. Open `http://<Mac IP>:<port>` in the TV browser once and make it the browser's home page. Or install the wrapper app from [tv-app/](tv-app/README.md): then `./hplayer tv` opens the player itself, with no browser bar and no pointer.
- **Firefox and its forks (Zen and others).** The same `ext/` folder: `about:debugging` → "This Firefox" → "Load Temporary Add-on" → `ext/manifest.json`. A temporary add-on is gone after the browser restarts. Set `HPLAYER_BROWSER=<app name>` (for example `Zen`) in `state/env`, so that an expired series link is refreshed in the browser that has the extension. The admin page and the extension work only on the Mac that runs the server.

## Mac app

`mac-app/build.sh install` builds `hplayer.app` into `~/Applications` with the Swift compiler from the Command Line Tools (`xcode-select --install`; Xcode is not needed). It is the admin page in its own window, plus a menu bar icon: whether the server runs, what plays on the TV (pause, next episode), download progress, "Open at login". Closing the window or pressing ⌘Q leaves it in the menu bar, out of the Dock and ⌘Tab; to quit it, use "Quit hplayer" in the menu bar. A notification pops up when a download finishes or a series you watch gets a new episode. If the server is not running, the app starts it. Build it from the folder you run hplayer from: the app remembers that path. Installing over a running app restarts it and the server, which interrupts playback.

## Files

    inputs/Show.S01E02.mp4    video (mp4/m4v/mov/webm), subfolders are fine
    inputs/Show.S01E02.json   {"title","series","season","episode","year","description"}, all optional
    inputs/Show.S01E02.jpg    poster (.jpg/.png/.webp)
    inputs/Show.S01E02.srt    subtitles (.srt/.vtt); several: Show.S01E02.English.srt, Show.S01E02.Русский.srt

Without the JSON, the season and episode are guessed from `S01E02` / `1x02` in the file name, and the series from the folder name.

## Chrome extension: downloading from sites

`ext/` catches the MP4 that the player on the page is playing (including HLS cut from an MP4, like `…/720.mp4:hls:seg-1-v1-a2.ts`) and hands it to hplayer to download.

Installation, once: `chrome://extensions` → "Developer mode" → "Load unpacked" → the `ext/` folder.

How to use it: open a film, press Play, click the extension icon, pick the quality and press "Download to hplayer". In a couple of seconds the film appears in the library, and you can watch it while it downloads. The voice-over is the one that was selected in the player.

- The server downloads in one long stream, always starting from the place the TV is watching right now, so seeking forward works too (it reconnects by itself when the CDN stalls). `HPLAYER_GRAB_MODE=chunks` switches back to 4 parallel 4 MB requests.
- Links live for a few hours. If a link has expired, the download pauses. Open the film's page and press Play: the extension passes the new link by itself.
- If the CDN is slow, the download in the admin page gets a link to the film's page: open it and press Play, and the fresh link is swapped in on the fly. For series episodes the server first tries to refresh the link itself.
- Unfinished downloads sit in `state/grabs/` and resume after a server restart. Deleting a film in the admin page cancels the download.

**Series.** On a series page the popup has a "Series" block: you pick the voice-over and quality and press "Add series to hplayer". All episodes appear in the library, and the ones not downloaded are marked ☁. Nothing is downloaded in advance: an episode downloads when you start it or when the player moves on to it by itself. The server gets a fresh link for it from the player, and in a few seconds it starts playing while the rest downloads. If the link to the player itself has expired too, the server opens the series page in Chrome in the background, the extension passes the new link and closes the tab. Series are stored in `state/series.json`.

**Which players are supported.** Out of the box: any direct MP4, and HLS that a CDN cuts from an MP4 on the fly (`…/720.mp4:hls:…`). Adding a whole series and switching the voice-over need a *source module* for that player: a small local Python file you write for the services you are entitled to use. The repository ships none; the interface is in [docs/sources.md](docs/sources.md).

Download only what you have the rights to.

## Recommendations

The TV home screen has a "You might like" row, picked from what was watched, using the TMDB catalogue (how it works: [docs/recommendations.md](docs/recommendations.md)). It needs a free TMDB key: themoviedb.org → sign up → Settings → API → Create. Put it in `state/tmdb_key.txt` (or the `TMDB_API_KEY` variable) and restart the server; both the API Key and the API Read Access Token work. Without a key there is simply no row.

With an OpenRouter key in `state/openrouter_key.txt` (or `OPENROUTER_API_KEY`), a language model (DeepSeek V4 Pro by default, about $0.5 a month) picks the row from the engine's candidates and says for each why you will like it. Without the key the engine builds the row on its own.

To take into account what you watched on sites before, copy the watch history page into a file and run `python3 recs.py import history.txt`. Your own ratings from elsewhere can go in as a JSON list ([docs/recommendations.md](docs/recommendations.md)); give all files in one command, an import replaces the one before it.

## TV remote

OK: pause · ◀▶: ±10 s · ▲▼: ±1 min · green button: audio track · yellow button: subtitles (each language in turn, then off) · red button: voice-over · CH+/CH−: previous or next episode · Back: exit. Progress is saved on the Mac, and there is "Continue" and auto-advance to the next episode.

**Deleting** ("Free up space" at the bottom of the home screen, "Delete…" on a series page): an episode, a film or a whole series, after a confirmation. Only the TV paired with the Mac can do it (`./hplayer tv pair`), other devices on the network do not see the buttons. An episode of an added series is erased and downloads again when you play it; films and your own files wait for 3 days under "Recently deleted" in the admin page (`HPLAYER_KEEP_DELETED_DAYS`), less if the disk is nearly full.

**Search** (🔍 at the top right of the home screen): an on-screen keyboard, results from TMDB (needs the TMDB key, see Recommendations). With a local source module that can search its site ([docs/sources.md](docs/sources.md)), a title's page also has "Find on sites": pick the match and the voice-over, and the series or film is added and plays from there.

## If it is slow

- ⚠ "moov at the end" in the admin page: the metadata sits at the end of the file, so starting and seeking are slow. Fixed without re-encoding:
  `brew install ffmpeg && ffmpeg -i in.mp4 -c copy -movflags +faststart out.mp4`
- The TV says "format not supported": you need H.264 or HEVC plus AAC in MP4. The TV browser usually does not play AC3/DTS audio:
  `ffmpeg -i in.mp4 -c:v copy -c:a aac -b:a 192k -movflags +faststart out.mp4`
- It is better to connect the Mac by cable or to 5 GHz Wi-Fi.
