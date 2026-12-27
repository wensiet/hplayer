// Watches every request a tab makes (its player iframes included) for MP4 video:
//   https://<cdn>/<hash>/movies/<id>/<token>/720.mp4:hls:seg-1-v1-a2.ts   (HLS cut from an MP4)
//   https://cdn.example/video.mp4                                                     (plain MP4)
// Found videos are kept per tab for the popup, and every fresh link is offered to hplayer so a
// download whose link expired resumes by itself once the player is opened again.

const MP4_RE = /\.(mp4|m4v)(:hls:|$|\?)/i;
const DEFAULT_SERVER = "http://localhost:8080";
const SKIP_TYPES = new Set(["main_frame", "sub_frame", "image", "stylesheet", "script", "font"]);

// same idea as grab.key_for on the server: one entry per video, whatever the token
function videoKey(base) {
  try {
    return new URL(base).pathname.replace(/\/md5\([^)]*\)/, "").replace(/\/[0-9a-f]{16,}:\d+(?::[^/]*)?(?=\/)/, "");
  } catch { return base; }
}

async function server() {
  const { server } = await chrome.storage.sync.get("server");
  return (server || DEFAULT_SERVER).replace(/\/+$/, "");
}

// Who made a request: Chrome gives the origin in `initiator`, Firefox the whole URL in `originUrl`.
function initiatorOf(d) {
  try { return d.initiator || new URL(d.originUrl).origin; } catch { return null; }
}

const lastSent = new Map(); // key -> time a fresh link was offered to hplayer

chrome.webRequest.onBeforeRequest.addListener(
  (d) => {
    if (d.tabId < 0 || SKIP_TYPES.has(d.type) || !MP4_RE.test(d.url)) return;
    const from = initiatorOf(d);
    if (from && /^(chrome|moz)-extension:/.test(from)) return;
    const hls = d.url.indexOf(":hls:");
    const base = hls >= 0 ? d.url.slice(0, hls) : d.url;
    const a = hls >= 0 ? /-a(\d+)\b/.exec(d.url.slice(hls)) : null;
    remember(d.tabId, {
      key: videoKey(base), url: d.url, base, hls: hls >= 0,
      audio: a ? +a[1] - 1 : null,
      referer: from ? from + "/" : null,
      seen: Date.now(),
    });
  },
  { urls: ["http://*/*", "https://*/*"] }
);

async function remember(tabId, v) {
  const k = "tab:" + tabId;
  const cur = (await chrome.storage.session.get(k))[k] || { videos: [] };
  const old = cur.videos.find((x) => x.key === v.key);
  if (old && old.base === v.base && Date.now() - old.seen < 20000 && old.audio === v.audio) return;
  cur.videos = [v, ...cur.videos.filter((x) => x.key !== v.key)].slice(0, 10);
  await chrome.storage.session.set({ [k]: cur });
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#e0a030" });
  chrome.action.setBadgeText({ tabId, text: String(cur.videos.filter((x) => x.hls).length || cur.videos.length) });

  if (Date.now() - (lastSent.get(v.key) || 0) > 10 * 60 * 1000) {
    lastSent.set(v.key, Date.now());
    try {
      const r = await fetch((await server()) + "/api/grab/refresh", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: v.base, referer: v.referer }),
      });
      const j = await r.json();
      if (j.job) chrome.action.setBadgeBackgroundColor({ tabId, color: "#3a9a4a" });
    } catch { /* hplayer is not running: fine */ }
  }
}

// Which iframes are players and which request carries the item being played: the extension knows no
// player itself, hplayer's local source modules tell it (GET /api/sources, see docs/sources.md).
let FRAME_RES = [], CAPTURE_RES = [];
async function loadSources() {
  try {
    const r = await fetch((await server()) + "/api/sources");
    const { sources } = await r.json();
    const res = (k) => sources.flatMap((s) => s[k] || []).map((p) => new RegExp(p, "i"));
    FRAME_RES = res("frame");
    CAPTURE_RES = res("capture");
  } catch { /* hplayer is not running: try again later */ }
}
loadSources();
setInterval(loadSources, 5 * 60 * 1000);
const matches = (list, url) => list.some((re) => re.test(url));

// The player's own page (an iframe) and what it asks its playlist API for: lets the popup offer
// "download the next episodes" and lets hplayer fetch fresh links for a series queue by itself.
chrome.webRequest.onBeforeRequest.addListener(
  (d) => {
    if (d.tabId < 0) return;
    if (d.type === "sub_frame" && matches(FRAME_RES, d.url)) {
      patchTab(d.tabId, { embed: d.url });
      refreshPlayer(d.tabId, d.url, d.documentUrl);
    } else if (d.method === "POST" && matches(CAPTURE_RES, d.url) && d.requestBody && d.requestBody.raw) {
      try {
        const body = new TextDecoder().decode(d.requestBody.raw[0].bytes);
        patchTab(d.tabId, { current: JSON.parse(body) });
      } catch { /* not what we expected */ }
    }
  },
  { urls: ["http://*/*", "https://*/*"], types: ["sub_frame", "xmlhttprequest"] },
  ["requestBody"]
);

// Tell hplayer about the fresh player link. If hplayer itself opened this tab to get one
// (".../page#hplayer-refresh", see series.py), close the tab again once that's done.
async function refreshPlayer(tabId, embed, page) {
  let tab = null;
  try { tab = await chrome.tabs.get(tabId); } catch { /* gone */ }
  const auto = !!(tab && tab.url && tab.url.includes("#hplayer-refresh"));
  if (tab && tab.url) page = tab.url.split("#")[0];
  try {
    await fetch((await server()) + "/api/queue/refresh", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ embed, page: page || null }),
    });
  } catch { /* hplayer is not running */ }
  if (auto) setTimeout(() => chrome.tabs.remove(tabId).catch(() => {}), 1500);
}

async function patchTab(tabId, patch) {
  const k = "tab:" + tabId;
  const cur = (await chrome.storage.session.get(k))[k] || { videos: [] };
  await chrome.storage.session.set({ [k]: Object.assign(cur, patch) });
}

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (info.url) chrome.storage.session.remove("tab:" + tabId); // navigated somewhere else
  const m = info.status === "complete" && tab && tab.url ? /#hplayer-fetch=([0-9a-f]+)/.exec(tab.url) : null;
  if (m) setTimeout(() => sendPage(tabId, m[1], tab.url), 1500);   // a moment for the page's own scripts
});

// hplayer opened this tab to read a page it cannot fetch by itself (a site behind a bot wall lets
// only a real browser in): hand it the page and its iframes, then close the tab. The extension knows
// no site: hplayer's local source module reads the page.
const pagesSent = new Set();
async function sendPage(tabId, id, url) {
  if (pagesSent.has(id)) return;
  let res;
  try {
    [res] = await chrome.scripting.executeScript({ target: { tabId }, func: () => ({
      html: document.documentElement.outerHTML, title: document.title,
      frames: [...document.querySelectorAll("iframe")].map((f) => f.src).filter(Boolean),
    }) });
  } catch { return; }
  const p = res && res.result;
  if (!p) return;
  if (/just a moment|checking your browser|подождите/i.test(p.title)) return;   // the wall's check: the real page comes next
  pagesSent.add(id);
  let next = await tellPage({ id, url: url.split("#")[0], html: p.html, frames: p.frames });
  for (let n = 0; next && n < 5; n++) next = await tellPage({ id, response: await pageRequest(tabId, next) });
  chrome.tabs.remove(tabId).catch(() => {});
}

// The answer may carry a request the source module wants made from that page, with the viewer's own
// session there (to save a rating, for one): {url, method, headers, body}, or nothing when it is done.
async function tellPage(msg) {
  try {
    const r = await fetch((await server()) + "/api/browser/page", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(msg),
    });
    return (await r.json()).request || null;
  } catch { return null; /* hplayer is not running */ }
}

// Made by the page itself (world MAIN), so the site sees its own page asking. Only to that page's own
// site: a request to anywhere else is refused.
async function pageRequest(tabId, q) {
  try {
    const [res] = await chrome.scripting.executeScript({ target: { tabId }, world: "MAIN", args: [q], func: async (q) => {
      try {
        const u = new URL(q.url, location.href);
        if (u.origin !== location.origin) return { status: 0, text: "refused: another site" };
        const r = await fetch(u.href, { method: q.method || "GET", headers: q.headers || {}, body: q.body || undefined, credentials: "same-origin" });
        return { status: r.status, text: (await r.text()).slice(0, 200000) };
      } catch (e) { return { status: 0, text: String(e) }; }
    } });
    return (res && res.result) || { status: 0, text: "no result from the page" };
  } catch (e) { return { status: 0, text: String(e) }; }
}
chrome.tabs.onRemoved.addListener((tabId) => chrome.storage.session.remove("tab:" + tabId));
