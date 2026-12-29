const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const gb = (n) => (n >= 1e9 ? (n / 1073741824).toFixed(2) + " GB" : Math.round(n / 1048576) + " MB");

let SERVER = "http://localhost:8080";
let tab = null, videos = [], page = {}, probe = null, seriesLoaded = false;
let SOURCES = [];   // hints from hplayer's local source modules (GET /api/sources): how players look

async function api(path, body) {
  const r = await fetch(SERVER + path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const text = await r.text();
  if (!r.ok) throw new Error(text || "HTTP " + r.status);
  return JSON.parse(text);
}

// ---------------------------------------------------------------- page metadata (top frame)
function scrapePage(markers) {
  const meta = (p) => (document.querySelector(`meta[property="${p}"],meta[name="${p}"]`) || {}).content || "";
  const h1 = document.querySelector("h1");
  const img = document.querySelector('img[itemprop="image"], .poster img, .film-poster img, .fposter img');
  return {
    docTitle: document.title, og: meta("og:title"), h1: h1 ? h1.innerText : "",
    image: meta("og:image") || (img && img.src) || "",
    description: meta("og:description") || meta("description"),
    // a player that lives on the page itself, with its seasons and voice-overs in the markup
    // (the selectors come from hplayer's source modules: the extension itself knows no site)
    episodes: markers.series.some((sel) => { try { return !!document.querySelector(sel); } catch { return false; } }),
    voice: markers.voice.map((sel) => { try { return ((document.querySelector(sel) || {}).textContent || ""); } catch { return ""; } })
      .join("").replace(/\s+/g, " ").trim(),
  };
}

// The Russian words below are not interface text: they match what sites put around a title.
function parseTitle(p) {
  let raw = (p.h1 || p.og || p.docTitle || "").trim();
  raw = raw.split(/\s+(смотреть|онлайн)\b|\s[|—–]\s/i)[0].trim();
  let year = null;
  const m = /\((\d{4})\)/.exec(raw) || /\((\d{4})\)/.exec(p.docTitle || "");
  if (m) year = +m[1];
  const title = raw.replace(/\s*\(\d{4}\)\s*/, " ").trim();
  let desc = (p.description || "").trim();
  if (/смотреть|онлайн|бесплатно/i.test(desc) && desc.length < 200) desc = ""; // SEO boilerplate
  return { title, year, description: desc };
}

async function posterDataUrl(url) {
  if (!url) return null;
  try {
    const r = await fetch(new URL(url, tab.url).href);
    const b = await r.blob();
    if (!/^image\/(jpeg|png|webp)$/.test(b.type) || b.size > 3e6) return null;
    return await new Promise((res) => { const fr = new FileReader(); fr.onload = () => res(fr.result); fr.readAsDataURL(b); });
  } catch { return null; }
}

// ---------------------------------------------------------------- capture section
async function loadCapture() {
  const k = "tab:" + tab.id;
  const data = (await chrome.storage.session.get(k))[k];
  videos = data ? data.videos.slice().sort((a, b) => b.hls - a.hls || b.seen - a.seen) : [];
  try {
    try { SOURCES = (await api("/api/sources")).sources || []; } catch { SOURCES = []; }
    const markers = { series: SOURCES.map((s) => s.series_marker).filter(Boolean), voice: SOURCES.map((s) => s.voice).filter(Boolean) };
    const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: scrapePage, args: [markers] });
    page = res.result || {};
  } catch { page = {}; }
  // an iframe player was seen, or the page itself is the player (then its URL is the player link)
  const embed = (data && data.embed) || (page.episodes ? tab.url.split("#")[0] : null);
  if (embed && !seriesLoaded) { seriesLoaded = true; loadSeries(embed, data && data.current); }
  if (!videos.length) {
    $("found").innerHTML = `<div class="mut">No video seen yet. Press <b>Play</b> in the player on the page, the link is caught by itself.</div>`;
    return;
  }
  const p = parseTitle(page);
  const v = videos[0];
  $("found").innerHTML = `
    <div class="found">
      <div class="poster" id="poster" style="${page.image ? `background-image:url('${esc(page.image)}')` : ""}"></div>
      <div style="flex:1;min-width:0">
        <label class="f" style="margin-top:0">Title</label>
        <div class="row"><input type="text" id="title" value="${esc(p.title)}"><input type="number" id="year" value="${esc(p.year || "")}" placeholder="year" style="width:70px"></div>
        <div class="mut" style="margin-top:4px">${v.audio != null ? `Voice-over: track ${v.audio + 1} (as in the player now)` : ""}</div>
      </div>
    </div>
    ${videos.length > 1 ? `<label class="f">Videos on the page</label><div class="q" id="vids">${videos.map((x, i) =>
      `<label title="${esc(x.base)}"><input type="radio" name="v" value="${i}" ${i ? "" : "checked"}><span>${esc(new URL(x.base).pathname.split("/").pop())}${x.hls ? " · player" : ""}</span></label>`).join("")}</div>` : ""}
    <label class="f">Quality</label><div class="q" id="qs"><span class="mut">checking…</span></div>
    <details><summary>Series / description</summary>
      <label class="f">Series, season, episode</label>
      <div class="grid"><input type="text" id="series" placeholder="series name"><input type="number" id="season" placeholder="season"><input type="number" id="episode" placeholder="episode"></div>
      <label class="f">Description</label><textarea id="desc">${esc(p.description)}</textarea>
    </details>
    <button class="acc big" id="go" disabled>⬇ Download to hplayer</button>
    <div id="msg" class="mut" style="margin-top:6px"></div>`;
  $("go").onclick = startGrab;
  const vids = $("vids");
  if (vids) vids.onchange = () => loadQualities(videos[+document.querySelector("input[name=v]:checked").value]);
  loadQualities(v);
}

async function loadQualities(v) {
  $("qs").innerHTML = `<span class="mut">checking…</span>`;
  $("go").disabled = true;
  try {
    probe = await api("/api/grab/probe", { url: v.url, referer: v.referer });
  } catch (e) {
    $("qs").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
    return;
  }
  if (!probe.variants.length) { $("qs").innerHTML = `<span class="bad">The CDN gave no file (link expired? reload the page)</span>`; return; }
  $("qs").innerHTML = probe.variants.map((x, i) =>
    `<label><input type="radio" name="q" value="${i}" ${x.current ? "checked" : ""}><span>${x.q ? x.q + "p" : "MP4"} · ${gb(x.size)}</span></label>`).join("");
  if (!document.querySelector("input[name=q]:checked")) document.querySelector("input[name=q]").checked = true;
  $("go").disabled = false;
}

async function startGrab() {
  const v = videos[+(document.querySelector("input[name=v]:checked") || { value: 0 }).value];
  const q = probe.variants[+document.querySelector("input[name=q]:checked").value];
  const title = $("title").value.trim();
  if (!title) { $("title").focus(); return; }
  $("go").disabled = true;
  $("msg").textContent = "Sending…";
  const meta = {
    title, year: $("year").value, description: $("desc").value.trim(),
    series: $("series").value.trim(), season: $("season").value, episode: $("episode").value,
    audio: v.audio, voice: filmVoice || (page.episodes ? "" : page.voice) || "",   // hplayer shows it and can switch it later
  };
  try {
    const r = await api("/api/grab", { url: q.url, referer: v.referer, page: tab.url, embed: filmEmbed, meta, poster: await posterDataUrl(page.image) });
    $("msg").textContent = r.created ? "Downloading. It can be watched as soon as it shows up in the library (a couple of seconds)." : "Already downloading, the link is refreshed.";
    loadJobs();
  } catch (e) {
    $("msg").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
    $("go").disabled = false;
  }
}

// ---------------------------------------------------------------- series: add the whole show
// The site's cookies go to hplayer only when a source module asked for them (its HINTS "cookies"),
// for a page that module claims: hplayer then asks that site for links as the logged-in user.
async function siteCookie(embed) {
  if (embed !== tab.url.split("#")[0]) return null;
  const wants = SOURCES.some((s) => s.cookies && (s.page || []).some((p) => new RegExp(p, "i").test(embed)));
  if (!wants) return null;   // only a source that asked for them gets the site's cookies
  try {
    return (await chrome.cookies.getAll({ url: embed })).map((c) => c.name + "=" + c.value).join("; ") || null;
  } catch { return null; }
}

let filmEmbed = null, filmVoice = null;   // a film's player and the voice-over it plays now
async function loadSeries(embed, current) {
  $("seriesBox").hidden = false;
  const cookie = await siteCookie(embed);
  let pl;
  try {
    pl = await api("/api/playlist", { embed, page: tab.url, cookie });
  } catch (e) {
    $("seriesBody").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
    return;
  }
  if (pl.kind !== "series") {
    filmEmbed = embed;
    filmVoice = ((pl.voices || []).find((v) => current && v.data === current) || {}).title || null;
    // the page itself lists episodes, yet the source read no series: say so instead of hiding the box
    if (page.episodes && embed === tab.url.split("#")[0]) {
      $("seriesBody").innerHTML = `<span class="bad">This page lists episodes, but hplayer could not read them. Reload the extension and open the page again.</span>`;
      return;
    }
    $("seriesBox").hidden = true;
    return;
  }
  const eps = [];   // flat watch order
  const voiceCount = new Map();
  let cur = null;
  for (const s of pl.seasons) for (const e of s.episodes) {
    eps.push({ season: s.season, episode: e.episode, title: e.title });
    for (const v of e.voices) {
      voiceCount.set(v.title, (voiceCount.get(v.title) || 0) + 1);
      if (current && v.data === current) cur = { season: s.season, episode: e.episode, voice: v.title };
    }
  }
  const voices = [...voiceCount.entries()].sort((a, b) => b[1] - a[1]);
  const name = parseTitle(page).title.replace(/\s*\([^)]*сезон[^)]*\)\s*/i, " ").replace(/\s+\d+\s*сезон.*$/i, "").trim();
  $("seriesBody").innerHTML = `
    <div class="mut">${pl.seasons.length} seasons, ${eps.length} episodes. All episodes show up in hplayer (greyed); an episode is downloaded when you play it or the player moves on to it.</div>
    <label class="f">Series name</label><input type="text" id="sName" value="${esc(name)}">
    <label class="f">Voice-over</label><select id="sVoice">${voices.map(([t, n]) =>
      `<option ${t === (cur ? cur.voice : page.voice) ? "selected" : ""} value="${esc(t)}">${esc(t)} · ${n} ep.</option>`).join("")}</select>
    <label class="f">Quality</label><select id="sQ"><option>2160</option><option selected>1080</option><option>720</option><option>480</option></select>
    <button class="acc big" id="sAdd">➕ Add series to hplayer</button>
    <div id="sMsg" class="mut" style="margin-top:6px"></div>`;
  $("sAdd").onclick = async () => {
    $("sAdd").disabled = true;
    $("sMsg").textContent = "Adding…";
    try {
      const r = await api("/api/series/add", {
        embed, page: tab.url, cookie, name: $("sName").value.trim() || name, voice: $("sVoice").value,
        quality: +$("sQ").value, description: parseTitle(page).description, poster: await posterDataUrl(page.image),
      });
      $("sMsg").textContent = `Done: ${r.episodes} episodes in hplayer. Play any of them on the TV.`;
      loadJobs();
    } catch (e) {
      $("sMsg").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
      $("sAdd").disabled = false;
    }
  };
}

// ---------------------------------------------------------------- jobs
const STATUS = {
  queued: "queued", downloading: "downloading", done: "done", cancelled: "cancelled",
  expired: "link expired: open the film and press Play, it resumes by itself", error: "error",
};
let jobsTimer;
async function loadJobs() {
  clearTimeout(jobsTimer);
  try {
    const { items, queue, series } = await api("/api/grabs");
    $("dot").classList.add("on");
    $("jobs").innerHTML = items.length ? items.map((j) => {
      const f = j.total ? j.have / j.total : 0;
      const eta = j.status === "downloading" && j.speed > 256 * 1024 && j.total ? Math.round((j.total - j.have) / j.speed / 60) : null;
      return `<div class="job ${j.status}" data-key="${esc(j.key)}" data-id="${esc(j.id)}">
        <div class="t"><span title="${esc(j.id)}">${esc(j.title)}</span>
          <button data-play ${j.streamable ? "" : "disabled"} title="Play on the TV">▶</button>
          ${j.status !== "done" ? `<button data-cancel title="Cancel and delete">✕</button>` : ""}</div>
        <div class="bar"><i style="width:${(f * 100).toFixed(1)}%"></i></div>
        <div class="mut ${j.status === "error" || j.status === "expired" ? "bad" : ""}">${esc(STATUS[j.status] || j.status)}${j.error && j.status === "error" ? ": " + esc(j.error) : ""}
          · ${j.total ? `${gb(j.have)} / ${gb(j.total)}` : ""}${j.status === "downloading" ? ` · ${(j.speed / 1048576).toFixed(1)} MB/s` : ""}${eta != null ? ` · ~${eta} min` : ""}${j.status === "downloading" && !j.total && !j.note ? " · connecting to the CDN…" : ""}${j.status === "downloading" && j.total && !j.streamable ? " · can be watched soon" : ""}${j.note ? ` · <span class="bad">${esc(j.note)}</span>` : ""}</div>
      </div>`;
    }).join("") : `<span class="mut">Empty.</span>`;
    if (queue && queue.items.length) {
      const pad = (n) => String(n).padStart(2, "0");
      $("jobs").innerHTML += `<div class="queue"><div class="t row"><span style="flex:1">Queued: ${queue.items.slice(0, 6).map((q) =>
        `S${pad(q.season)}E${pad(q.episode)}`).join(", ")}${queue.items.length > 6 ? ` and ${queue.items.length - 6} more` : ""}</span>
        <button id="qClear" title="Clear the queue">✕</button></div>${queue.note ? `<div class="bad">${esc(queue.note)}${/^https?:/.test(queue.page || "") ? ` <a href="${esc(queue.page)}" target="_blank">open the page ↗</a>` : ""}</div>` : ""}</div>`;
      $("qClear").onclick = async () => { await api("/api/queue/clear", {}); loadJobs(); };
    }
    if (series && series.length) {
      $("jobs").innerHTML += `<div class="queue"><h3>Series in hplayer</h3>${series.map((s) =>
        `<div class="row" data-sid="${esc(s.id)}"><span style="flex:1">${esc(s.name)} <span class="mut">· ${esc(s.voice || "")} · ${s.quality}p · downloaded ${s.downloaded}/${s.episodes}</span>${s.note ? `<div class="bad">${esc(s.note)}</div>` : ""}</span>
          ${s.page ? `<a href="${esc(s.page)}" target="_blank" title="Open the source">↗</a>` : ""}
          <button data-srm title="Remove the series (downloaded episodes stay)">✕</button></div>`).join("")}</div>`;
    }
    if (items.some((j) => j.status === "downloading" || j.status === "queued") || (queue && queue.items.length)) jobsTimer = setTimeout(loadJobs, 1500);
  } catch (e) {
    $("dot").classList.remove("on");
    $("jobs").innerHTML = `<span class="bad">hplayer is unavailable (${esc(SERVER)}). Start it: <code>./hplayer start</code></span>`;
    jobsTimer = setTimeout(loadJobs, 3000);
  }
}

$("jobs").addEventListener("click", async (e) => {
  const srow = e.target.closest("[data-sid]");
  if (srow && e.target.matches("[data-srm]")) {
    if (!confirm("Remove the series from hplayer? Downloaded episodes stay.")) return;
    await api("/api/series/remove", { id: srow.dataset.sid }).catch((err) => alert(err.message));
    return loadJobs();
  }
  const row = e.target.closest(".job"); if (!row) return;
  if (e.target.matches("[data-cancel]")) {
    if (!confirm("Cancel the download and delete what was downloaded?")) return;
    await api("/api/grab/cancel", { key: row.dataset.key }).catch((err) => alert(err.message));
    loadJobs();
  } else if (e.target.matches("[data-play]")) {
    const id = row.dataset.id;
    try {
      const { tv } = await api("/api/remote/status");
      if (tv && tv.age < 6) await api("/api/remote/cmd", { cmd: "play", id });
      else await api("/api/tv/open", { path: "/#play/" + encodeURIComponent(id) });
      e.target.textContent = "✓";
    } catch (err) { alert("TV: " + err.message); }
  }
});

// ---------------------------------------------------------------- init
(async () => {
  const { server } = await chrome.storage.sync.get("server");
  SERVER = (server || SERVER).replace(/\/+$/, "");
  $("server").value = SERVER;
  $("server").onchange = async () => {
    SERVER = $("server").value.trim().replace(/\/+$/, "") || "http://localhost:8080";
    await chrome.storage.sync.set({ server: SERVER });
    loadJobs();
  };
  $("admin").onclick = (e) => { e.preventDefault(); chrome.tabs.create({ url: SERVER + "/admin" }); };
  [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  loadJobs();
  // Firefox treats host permissions as optional (the user can switch them off, a temporary add-on
  // may start without them). Without them neither the video links nor hplayer itself are reachable.
  const sites = { origins: ["<all_urls>"] };
  if (!(await chrome.permissions.contains(sites))) {
    $("found").innerHTML = `The extension needs access to sites: without it, it sees no video on the page and cannot reach hplayer.
      <button class="acc big" id="grant">Allow access</button>`;
    $("grant").onclick = async () => { if (await chrome.permissions.request(sites)) location.reload(); };
    return;
  }
  if (tab) loadCapture();
  chrome.storage.session.onChanged.addListener((ch) => { if (tab && ch["tab:" + tab.id] && !videos.length) loadCapture(); });
})();
