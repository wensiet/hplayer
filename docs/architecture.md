# Architecture decisions

## No dependencies

Python 3 standard library only. No `pip install`, no venv, no build step: the project runs on any Mac with python3. That is why the WebSocket for webOS (`tv.py`), the MP4 box parsing (`server.py`) and SSDP are written by hand. Do not add third-party packages without a very strong reason.

## HTTP with Range instead of streaming

`ThreadingHTTPServer` serves files with Range support, plus a large send buffer so that the Wi-Fi link is fully used. The TV decides by itself how far ahead to download.

## Virtual MP4 for the TV (`build_layout`)

The LG demuxer gives up if `mdat` starts far from the beginning of the file: at 65 MB it gave up, at 9 MB it worked. This happens when `moov` is huge, for example because of 11 audio tracks. The server builds a *virtual* file: the original bytes up to `moov`, then a compact `moov` with one video track and one audio track (`stco`/`co64` offsets shifted), then the rest of the file. The threshold is `MAX_MOOV_FOR_TV = 8 MB`. The file on disk is not changed. Switching the audio track works the same way.

## Downloader (`grab.py`)

- The file is created up front as a sparse file of full length (`.part`). It is filled in 4 MB chunks in 4 threads.
- **We download from the place the TV is reading.** Seeking forward moves the download there, and a read of a chunk that is not downloaded yet waits for it.
- As soon as `ftyp + moov + mdat header` have arrived, a symlink to the `.part` appears in `inputs/`, and the TV can already watch. When everything is downloaded, the `.part` takes the symlink's place.
- A 403/404/410 response means the link has expired, and the download is paused (`expired`). A fresh link from the extension picks it up from the same place. The video key (`key_for`) does not depend on tokens in the URL.
- **Every chunk must come from the same file size as the first one.** If the total in `Content-Range` differs from the size being built, the chunk is not written and is retried after a pause; a fresh link to another size is refused too. Why: the same CDN URL can answer with two different encodes (a 1080p episode once came as 512 MB and 947 MB from different requests). Chunks of both mixed into one file made it play for about half a minute and freeze, with the browser waiting on bytes that were not there.
- If a chunk takes longer than 90 s to download (the CDN sometimes hangs on an uncached range), it is put aside with a growing pause, while the others keep downloading.
- State is stored in `state/grabs/*.json` and survives a server restart.
- **Series downloads use the player's fresh link, which goes through the CDN's balancer.** A link caught by the extension points straight at one CDN node (e.g. `sierra.host…`); the player's fresh link points at the balancer (`host…`), which redirects every request to a free node. That is why the site played fast while we crawled on the node we got hours ago (seen live). So every unfinished series download asks the player for a fresh link when the server starts, and every 30 s the real speed of each series download (all workers) is measured: below `HPLAYER_SLOW_MBPS` (3 MB/s) it takes a fresh link and the next 30 s window judges it A/B, switching back if it is 1.5× slower. At most one try per 2 min per download. One-off probes were not used: the same link measured 0 and 0.8 MB/s a minute apart.
- **A fresh link is always to the same quality and the same file.** The player resolves a directory of `<quality>.mp4` files; when the balancer did not answer the size check of 1080p in time, the code silently fell back to 720p or 480p (seen live: three asks gave 234, 499 and 920 MB). Swapping now asks for exactly the quality being downloaded (up to 3 times) and checks the size; choosing a quality for a new episode asks twice before deciding a quality is missing.

## Series (`series.py`)

- An episode that is not downloaded has exactly the same id in the library as its file path will be (`Show/Show.S01E03.mp4`). So progress, ordering and "next episode" work the same before and after the download.
- When the TV requests `/media/<id>`, the server gets a fresh link from the player (`playlist.py`), starts the download and responds as soon as the beginning of the file is in place.
- **One download per episode, however many requests.** Starting an episode is locked per episode: a second request waits for the first one's job. Why: the TV asks again while a slow CDN is still picking a link, and both requests used to start a download ("S01E05" and "S01E05 [2]" side by side, twice the traffic). The video key also drops a `:<token>` after `<hash>:<time>` in the path, so a fresh link to the same file is recognised as the same video.

## Player support (`playlist.py`)

Works with embeddable Playerjs players: `https://<host>/embed/<id>/<token>`, a playlist in the `#2…` format (obfuscated base64), fresh links via `POST /api/playlist/load`. Everything that depends on a specific player is gathered in `playlist.py` (`EMBED_RE`, `LOAD_PATH`, `video_prefix`) and in `EMBED_RE` in `ext/background.js`. **Specific sites are not named in the code or the documentation.**

- **A second kind: the player lives on the site page itself** (no iframe; seasons and voice-overs in the markup, links from the site's `/ajax/get_cdn_series/`). The page URL plays the part of the player link. The popup recognises it from the page markup (`[data-season_id][data-episode_id]`), not from network requests, so a series can be added before anything is played. Why: there is no iframe to catch, and the page URL never expires, so the "reopen the page in the browser" refresh is skipped for it.
- **Each voice-over's episode list is read separately** (one request per voice, 6 at a time). Why: voices of one show have different episodes, and a voice picked from the page's default list could miss episodes.
- **The site's cookies go to hplayer with the series and are kept in `state/series.json`** (and the job files). Every request hplayer makes to that site carries them; the CDN never gets them. Why: a paid account unlocks better qualities ("Ultra", 2K/4K), and hplayer fetches links on its own, long after the popup is closed. Only for the page kind: an iframe player is another host and does not need them. If the account is logged out, add the series again to refresh them.
- **The paid quality is preferred at the same resolution, but a file under 30 MB under a paid label is skipped.** Why: without a paid account the site serves a few-MB ad clip under that label instead of an error.

## TV

- **One interface, one connector per brand (`tv.py`).** `class TV` is what hplayer needs from a TV: `connect()` (pairing on first use), `power_on()`, `open_url()`, `browser_in_front()`, `close()`. What only some TVs can do is named in `features` (`button`: press remote keys, `apps`: tell and close the app in front), and the server asks for the feature, never for the brand. `LG` (webOS: SSAP over WebSocket, TLS, port 3001) and `Samsung` (Tizen: the remote-control channel over WebSocket, TLS, port 8002) implement it; the base class keeps the address, the pairing key, the pinned certificate and the Wake-on-LAN MACs in `state/tv.json` and wakes the TV the same way for both. Why: the server and the CLI must not care which TV is in the house, and a new brand is one subclass listed in `KINDS`.
- **`open_url()` returns whether the TV really went to the URL.** A 2023 Samsung (CU7 series, firmware 22.43) ignores the launch message that carries a URL, has no web-app launch and does not list its browser in DIAL; all it can do is bring its browser up (REST, port 8001). The connector tries the URL first, then falls back to that and returns `False`. The server then starts the video through the poll channel once the TV page reports in. So on such a TV the hplayer page has to be the browser's home page. Not done: typing the URL with simulated remote keys, it depends on what the browser has on screen.
- **A wrapper app for the Samsung TVs that take no URL (`tv-app/`).** A Tizen package whose only page navigates to the player; when it is installed, `open_url()` starts it instead of the browser. Why: the app needs no address (it knows where to go), has no browser bar and no pointer, and can ask for the remote keys a browser page never gets. It is optional and per TV: the package is signed against one TV's id with its owner's Samsung certificate, so it cannot be shipped built, and building it needs Tizen Studio and developer mode on the TV. This is the one place that breaks "install nothing", and only for the owner of such a TV. Its script is a separate file: a Tizen app does not run inline scripts (the first build showed a dark screen and nothing else).
- **A ping is answered with its own payload.** A Samsung TV hangs up about 20 s after a pong that does not echo the ping. LG does not care.
- MAC addresses for Wake-on-LAN are taken from the TV itself (`connectionmanager/getinfo`) on the first connection and stored in `state/tv.json`. When the TV is off, neither SSDP nor SSAP responds, so the MAC can no longer be learned at that point.
- The TV is found via SSDP, so the terminal needs the "Local Network" permission in macOS.
- The TV page is written in ES5 (`var`, no arrow functions) and without libraries: the webOS browser is old.
- **We watch the TV with a subscription, not polling.** To intercept the Rakuten button, the server subscribes to `getForegroundAppInfo` once, and the TV itself sends an event when the app changes. There is no traffic when idle. A switched-off TV is detected through TCP keepalive (the OS sends a tiny packet every 30 s, and the server does not wake up for it), then the server waits for the TV to reappear on the network and checks for that every 10 s. Measured: the server together with a running episode download uses ~0.5% of one core, and the energy impact as estimated by macOS is 0.3 (a browser with an open tab is usually 5–30). Why: the server runs all the time on a laptop, so it has to be invisible to the battery.
- Mac→TV commands are delivered through polling (poll) from the TV page, not through push: it is simpler and works in any browser.

## Extension: one code base for Chrome and Firefox

- **`ext/` loads in both browsers as it is, there is no second copy and no build step.** The WebExtensions API is already the common interface. The differences fit in the manifest and one function:
  - `background` lists both `service_worker` (Chrome) and `scripts` (Firefox has no extension service workers); each browser ignores the other key.
  - `content_security_policy` is set explicitly: Firefox's default for Manifest V3 adds `upgrade-insecure-requests`, which turns every request to `http://localhost` into https and breaks the link to hplayer.
  - `browser_specific_settings.gecko.id`: without a fixed id `storage.sync` does not work in a temporarily loaded Firefox add-on.
  - `initiatorOf()` in `background.js`: Chrome names the requesting site in `initiator`, Firefox in `originUrl`. The CDN needs it as the Referer.
  - The popup asks for access to sites when it is missing: Firefox treats host permissions as optional.
- **The browser that refreshes an expired player link is a setting (`HPLAYER_BROWSER`, default `Google Chrome`).** The server opens the page with `open -a <app>`; it has to be the browser that has the extension, and its app name cannot be learned from a request.

## Process

- **`state/env` holds this machine's settings** (`KEY=value` lines: port, browser), `./hplayer` loads it on every command. Why: a port given only to `start` made `status`, `stop` and `tv` look at the wrong one.
- `./hplayer` — a single bash script: start/stop/status/logs. The PID and the log live in `state/`.
- **`stop` and `status` check that the pid in `state/server.pid` is our `server.py`.** The file outlives a reboot or a crash, and the same number may then belong to another process: `stop` used to kill it, and `start` refused to start ("already running").
- `caffeinate -i` keeps the Mac awake while the server is running.
- Auto-deletion runs once an hour in a background thread. An error in it never brings the server down.

## Security

- **No login, but with an Origin check.** The server is meant for a home network, there are no accounts (see product.md). But any page open in the browser can send a POST to `localhost:8080`. So a POST is accepted only without `Origin` (curl, the old TV browser), with the server's own `Origin`, or from the extension (`chrome-extension://`). GET requests change nothing.
- **Managing is for the Mac only (`client_ok` in `server.py`).** A loopback client gets the whole API. Any other address gets only what the TV page needs: the page itself, `/api/library`, `/media`, `/file`, `/subs`, `/api/progress` and the remote poll/status. Why: there is no login, so without this any device on the home network could delete the library, move videos out of `~/Downloads`, or make the server fetch an arbitrary URL (a loopback-only service included) and read the answer back through `/media`. The price: the admin page and the extension work only on the Mac that runs the server.
- **An allowlist of names in `Host`** protects against DNS rebinding (a foreign domain that points to our IP). IP addresses, `localhost`, `*.local`, single-word names and names from `HPLAYER_HOSTS` (comma-separated) are accepted. Everything else gets a 403, including GET.
- **The extension ID is not pinned.** An unpacked extension's ID depends on the folder path and is different for everyone, so any `chrome-extension://` is accepted. This is acceptable: an installed extension can make requests to localhost anyway.
- **There is no token**, deliberately. The TV browser is opened from a bookmark, and typing a token with the remote is inconvenient. If access from outside the home is ever needed, a token is needed.
- **File names from the extension are sanitized**: `/` and `\` in the title are replaced, and the final path must lie inside `inputs/`. The title comes from the site's page and cannot be trusted.
- **The server only follows links to the player or to a site page of the shape `/<id>-<slug>.html`** (`playlist.is_embed`) from `/api/queue` and `/api/series/add`. There is no restriction on local network addresses: the CDN and the player can be anywhere, and POSTs from foreign sites are cut off by the Origin check.
