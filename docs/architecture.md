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
- If a chunk takes longer than 90 s to download (the CDN sometimes hangs on an uncached range), it is put aside with a growing pause, while the others keep downloading.
- State is stored in `state/grabs/*.json` and survives a server restart.

## Series (`series.py`)

- An episode that is not downloaded has exactly the same id in the library as its file path will be (`Show/Show.S01E03.mp4`). So progress, ordering and "next episode" work the same before and after the download.
- When the TV requests `/media/<id>`, the server gets a fresh link from the player (`playlist.py`), starts the download and responds as soon as the beginning of the file is in place.

## Player support (`playlist.py`)

Works with embeddable Playerjs players: `https://<host>/embed/<id>/<token>`, a playlist in the `#2…` format (obfuscated base64), fresh links via `POST /api/playlist/load`. Everything that depends on a specific player is gathered in `playlist.py` (`EMBED_RE`, `LOAD_PATH`, `video_prefix`) and in `EMBED_RE` in `ext/background.js`. **Specific sites are not named in the code or the documentation.**

## TV

- LG is controlled via SSAP over WebSocket (TLS, port 3001). The pairing key and the certificate fingerprint are stored in `state/tv.json`.
- MAC addresses for Wake-on-LAN are taken from the TV itself (`connectionmanager/getinfo`) on the first connection and stored in `state/tv.json`. When the TV is off, neither SSDP nor SSAP responds, so the MAC can no longer be learned at that point.
- The TV is found via SSDP, so the terminal needs the "Local Network" permission in macOS.
- The TV page is written in ES5 (`var`, no arrow functions) and without libraries: the webOS browser is old.
- **We watch the TV with a subscription, not polling.** To intercept the Rakuten button, the server subscribes to `getForegroundAppInfo` once, and the TV itself sends an event when the app changes. There is no traffic when idle. A switched-off TV is detected through TCP keepalive (the OS sends a tiny packet every 30 s, and the server does not wake up for it), then the server waits for the TV to reappear on the network and checks for that every 10 s. Measured: the server together with a running episode download uses ~0.5% of one core, and the energy impact as estimated by macOS is 0.3 (a browser with an open tab is usually 5–30). Why: the server runs all the time on a laptop, so it has to be invisible to the battery.
- Mac→TV commands are delivered through polling (poll) from the TV page, not through push: it is simpler and works in any browser.

## Process

- `./hplayer` — a single bash script: start/stop/status/logs. The PID and the log live in `state/`.
- `caffeinate -i` keeps the Mac awake while the server is running.
- Auto-deletion runs once an hour in a background thread. An error in it never brings the server down.

## Security

- **No login, but with an Origin check.** The server is meant for a home network, there are no accounts (see product.md). But any page open in the browser can send a POST to `localhost:8080`. So a POST is accepted only without `Origin` (curl, the old TV browser), with the server's own `Origin`, or from the extension (`chrome-extension://`). GET requests change nothing.
- **Managing is for the Mac only (`client_ok` in `server.py`).** A loopback client gets the whole API. Any other address gets only what the TV page needs: the page itself, `/api/library`, `/media`, `/file`, `/subs`, `/api/progress` and the remote poll/status. Why: there is no login, so without this any device on the home network could delete the library, move videos out of `~/Downloads`, or make the server fetch an arbitrary URL (a loopback-only service included) and read the answer back through `/media`. The price: the admin page and the extension work only on the Mac that runs the server.
- **An allowlist of names in `Host`** protects against DNS rebinding (a foreign domain that points to our IP). IP addresses, `localhost`, `*.local`, single-word names and names from `HPLAYER_HOSTS` (comma-separated) are accepted. Everything else gets a 403, including GET.
- **The extension ID is not pinned.** An unpacked extension's ID depends on the folder path and is different for everyone, so any `chrome-extension://` is accepted. This is acceptable: an installed extension can make requests to localhost anyway.
- **There is no token**, deliberately. The TV browser is opened from a bookmark, and typing a token with the remote is inconvenient. If access from outside the home is ever needed, a token is needed.
- **File names from the extension are sanitized**: `/` and `\` in the title are replaced, and the final path must lie inside `inputs/`. The title comes from the site's page and cannot be trusted.
- **The server only follows links to the player** (`playlist.is_embed`) from `/api/queue` and `/api/series/add`. There is no restriction on local network addresses: the CDN and the player can be anywhere, and POSTs from foreign sites are cut off by the Origin check.
