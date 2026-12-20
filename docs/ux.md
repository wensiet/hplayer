# UX decisions

Entry format: the **decision**, then why. Add new entries to the right section, not to the end of the file.

## Player on the TV (`web/index.html`)

- **Remote only, spatial navigation with the arrows.** The TV has no mouse or keyboard, focus moves across a grid, OK activates.
- **Remote layout:**
  - OK: pause;
  - ◀▶: ±10 s, ▲▼ and FF/RW: ±1 min;
  - green button: next audio track, yellow or red button: subtitles;
  - CH+/CH− and ⏭⏮: previous or next episode;
  - Back: exit, or, if the next-episode card is on the screen, the card closes.

  Why: the LG remote has few buttons. Seeking with the arrows is the most frequent operation, so they carry a short and a long step.
- **Samsung remote codes are accepted next to LG's** (Back, play/pause, CH+/CH−, next/previous track). Not verified on a TV: which keys a Samsung browser passes to a page depends on the model, the admin remote is the fallback.
- **The mouse pointer is hidden on the player screen, not in the library.** A Samsung browser in pointer mode keeps its arrow over the film; in the library the pointer may be the only way to pick a card.
- **Fullscreen turns on with the first press of a remote button.** The browser allows fullscreen only in response to a user action, and without it the LG browser bar is visible.
- **If the server opened the browser (from the admin page, "▶ On TV"), fullscreen turns on by itself.** When a fresh page has reported in and is not in fullscreen yet, the server clicks the Magic Remote pointer on an empty spot of the page for the user through the webOS input socket (`tv.py` `click_page()`; TVs without it get an OK press, `HPLAYER_FS_KEY`). Why a click and not OK: when the browser reloads a tab that is already open, keyboard focus stays on the browser's own bar and OK goes there, the page never sees it (seen live); a click always lands on the page. Of the keys, the LG browser counts only OK as a user action: the blue button and the arrows do not work, this has been tested. The press that turns on fullscreen does nothing else: for 0.8 s the page ignores OK and click (webOS also turns OK into a click), so nothing opens and nothing gets paused. The same applies to the physical remote: the first OK only goes fullscreen. The button is set with `HPLAYER_FS_KEY`. Why: a person sits on the couch with the remote and should not have to press an extra button just to hide the browser bar.
- **The Rakuten TV button on the remote opens hplayer.** The TV itself tells the server which app is on the screen (a subscription, no polling). As soon as it is Rakuten TV (`ui30`), the server closes it and opens the player where you left off: at the unfinished episode, at the one after a finished episode, or at the home page. Fullscreen turns on by itself. The app is set with `HPLAYER_TV_BUTTON_APP`, an empty value turns the interception off. Why: webOS does not let you remap buttons and does not report presses, but it does report which app is open. Rakuten was chosen because it is not used, and the remote has a button for it. Prime Video was left alone, and the button with 4 dots cannot be intercepted: it opens an on-screen panel, not an app.
- **A stalled stream is reopened from the current second.** The TV browser does not always recover an interrupted stream by itself: after a dropped connection (a server restart, a Wi-Fi blip) it can sit on one second while the server still has bytes queued and the status still reports "playing". If the position has not moved for 8 s while playing and not seeking (and is past 1 s), the page reopens the stream at the current time with a "Reconnecting…" toast, up to 3 times; 20 s of normal playback resets the count. Why: a network hiccup must not leave the viewer with a frozen picture until they press Back and open the episode again. A corrupt file is not helped by this (it fails all 3 tries), which is fine: the cause is then the file, not the link.
- **Routing through the hash, "Back" = `history.back()`.** The "Back" button on the remote behaves as in any TV app.
- **"Watched" = reached the credits.** The credits are the last `min(90 s, 10%)` of the duration: for a 22-minute episode that is the last 90 s, for a 10-minute video the last minute. It is one rule on the TV, in the admin page and in auto-deletion (`series.is_watched`), so that they do not diverge. It used to be `max(5%, min(3 min, 15%))`: for "Rick and Morty" the card appeared 3 minutes before the end, long before the real credits.
- **When the credits start, the "Next episode" card only offers**: OK starts the next episode, "Back" hides the card. The episode itself switches only when the video has ended, with a 5 s countdown, and pausing stops the countdown. Why: auto-advance 10 s after the start of the "credits" cut off the end of the episode and the post-credits scenes.
- **The "⏭ Next" button and the next-episode card sit at the top right**, not the bottom right. At the bottom they overlapped the episode title and description in the player panel.
- **"Continue" on the home page:** what you have started, most recent first, plus the next episode of a series if the last one you watched is finished.
- **Focus on the series page:** the episode where you stopped, then the last selected one, then the first unwatched one.
- **Download badges on cards:** ☁ means not downloaded yet (it downloads when you start it), ⬇ N% means it is downloading. When you move to an episode that is not downloaded, "downloading…" pops up, so that the pause before the start does not look like a failure.
- **The home page is not rebuilt when its content has not changed, and a carousel repaint never moves the page.** The list is refreshed every 30 s, so it used to be re-rendered whole each time; the old TV browser drops keyboard focus when `innerHTML` is replaced and the next arrow press landed back at the top. Now `renderHome()` compares the HTML and only re-renders on a change; the carousel refocuses itself after switching a slide (without scrolling), and after a rebuild the scroll stays where the viewer was unless the focused card is out of view from there.
- **Errors are shown as a toast with a code** (for example "The TV could not open the video (4)"), so that a photo of the screen makes it clear what happened.
- **Progress is stored on the Mac, not in the TV.** It survives clearing the TV browser and is visible in the admin page.

## Admin page (`/admin`, on the Mac)

- **The admin page opens only on the Mac itself (`http://localhost:<port>/admin`).** From a phone or another computer it answers 403. Why: the server has no login, see "Security" in architecture.md.
- **Everything in one place:** drag&drop upload, metadata, posters, subtitles, bulk episode numbering, deletion, "▶ On TV" and a remote.
- **Recommendations panel, at the bottom of the right column** (after "From Downloads"), so the right column stays TV · Upload · downloads first: what was computed and when, how many titles, what the AI pick did (picks, its own, time, cost, or the error), the counts of "not interested" / "already watched", and a **Recompute now** button. The recompute runs in the background, the panel polls `/api/recs` until it is done and shows the result; the button is disabled while it runs or without a TMDB key. Why: the row recomputes by itself only once a day, and after the feedback buttons on the TV or an imported history there was no way to see the new row without waiting or `curl`.
- **"From Downloads":** a video from `~/Downloads` can be added even if the browser is still downloading it. A link is put in place, and when the download finishes, the file moves to `inputs/` by itself.
- **"▶ On TV" works even if the TV is on its home screen.** The server asks the TV which app is on the screen (`getForegroundAppInfo`). If it is not the browser, or the player page is in a background tab (`document.hidden`), the browser is opened straight at the video. Otherwise the command goes to the open page. Why: webOS does not stop a page after Home, it keeps sending status, and the admin page considered the TV "online" although nothing appeared on the screen.
- **"Remove series…" is tucked away at the bottom of an expanded series**, it is an inconspicuous link, not a button in the header. It also works for a series where nothing is downloaded. It removes the subscription, the queue and the downloads, and after a confirmation the downloaded episodes too. Why: on the main screen a series removal button is too prominent and easy to press by accident, and it is rarely needed.
- **"▶ On TV" and "Open the player on the TV" also work with the TV switched off.** The server wakes the TV with Wake-on-LAN (packets to the MACs of the Wi-Fi and the wired port), and if the TV is on with the screen off, it just turns the screen on. Then it opens the player. There is no separate "Turn on the TV" button in the admin page: turning the TV on only makes sense in order to watch something. Why: looking for the remote just to turn on the TV and open the browser is an extra step, since the Mac controls the TV anyway. After waking up, webOS shows its home screen on top of everything a few seconds later, and the browser goes to the background (tested). So for another 25 s the server checks that the browser is on the screen and reopens the player if needed.
- **"▶ On TV" on a TV that cannot be given a URL** (newer Samsung): the browser, or the wrapper app from `tv-app/` when it is installed, is brought up and the video starts as soon as the hplayer page in it reports in. Without the app the hplayer page has to be the TV browser's home page.
- **A remote in the admin page.** The TV polls the server, the admin page sends commands. You can control it from the Mac if the remote is lost.
- **A "⚠ moov at the end" warning**, not silent re-encoding: the user sees why it is slow, and the README has a command that fixes it.
- **The disk indicator** (free / used by series) turns red when there is less space than the threshold. The hover tooltip shows the auto-cleanup rules and how much it will delete at the next check. The user learns about the deletion plan in advance, not afterwards.

## Chrome / Firefox extension (`ext/`)

- **A three-step flow:** open a film, press Play, click the icon and "Download to hplayer". The user does not look for anything in DevTools: the extension itself catches what the player is playing and offers the quality.
- **The voice-over is the one selected in the site's player.** There is no need to pick it a second time in the popup.
- **A series is added whole, but nothing is downloaded in advance.** All episodes appear in the library (☁), and the one you start is the one that downloads. Why: a season takes tens of GB, and people watch an episode a day.
- **An expired link is fixed without the user's involvement.** The server opens the page in Chrome in the background, the extension hands over a fresh link and closes the tab. If that did not work, the download pauses and continues when the user opens the page themselves.

- **If the CDN is slow, the user learns right away what to do.** "Slow" means 3 errors in a row while downloading. Then the download in the admin page gets a "The CDN is slow: open the page and press Play ↗" link, and the TV shows a hint once a minute. A fresh link from the extension is swapped into the running download on the fly, without a pause. For series episodes the server first gets a fresh link from the player itself (at most once every 2 min), and it often leads to a different CDN node. Why: the download used to silently retry dozens of times, while the TV showed "Format error" with no explanation.

## Auto-deletion

- **Only episodes downloaded by the extension are deleted.** They can be downloaded again, so deleting them is safe.
- Watched ones are deleted after 2 days, untouched ones after 30. If there is less than 20 GB of free space, the oldest watched ones go first. Everything is configured with the `HPLAYER_KEEP_*` and `HPLAYER_MIN_FREE_GB` variables.
- **Never deleted**: whatever is playing on the TV right now, and the episode after it.

## Look

- **One accent colour, amber `#f2b84b` on graphite `#0f1114`,** on the TV page, the admin page, the icon and the banner. Why: a dark screen with one warm accent reads well from the couch, and the same colours everywhere make it feel like one product.
- **The icon is a dark TV with a glowing amber play button** (generated with Meshy, nano-banana-pro, the user's pick of three). It is used for the extension (16–128 px), the tab icon of the TV and admin pages, the Samsung app and the README banner. Why this one: it stays readable at 16 px; the "cosy TV on a wooden stand" option turned into mush that small.
