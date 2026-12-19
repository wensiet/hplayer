const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const gb = (n) => (n >= 1e9 ? (n / 1073741824).toFixed(2) + " ГБ" : Math.round(n / 1048576) + " МБ");

let SERVER = "http://localhost:8080";
let tab = null, videos = [], page = {}, probe = null, seriesLoaded = false;

async function api(path, body) {
  const r = await fetch(SERVER + path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const text = await r.text();
  if (!r.ok) throw new Error(text || "HTTP " + r.status);
  return JSON.parse(text);
}

// ---------------------------------------------------------------- page metadata (top frame)
function scrapePage() {
  const meta = (p) => (document.querySelector(`meta[property="${p}"],meta[name="${p}"]`) || {}).content || "";
  const h1 = document.querySelector("h1");
  const img = document.querySelector('img[itemprop="image"], .poster img, .film-poster img, .fposter img');
  return {
    docTitle: document.title, og: meta("og:title"), h1: h1 ? h1.innerText : "",
    image: meta("og:image") || (img && img.src) || "",
    description: meta("og:description") || meta("description"),
  };
}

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
  if (data && (videos.length || data.embed)) {
    try {
      const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: scrapePage });
      page = res.result || {};
    } catch { page = {}; }
  }
  if (data && data.embed && !seriesLoaded) { seriesLoaded = true; loadSeries(data); }
  if (!videos.length) {
    $("found").innerHTML = `<div class="mut">Видео пока не видно. Нажми <b>Play</b> в плеере на странице, ссылка поймается сама.</div>`;
    return;
  }
  const p = parseTitle(page);
  const v = videos[0];
  $("found").innerHTML = `
    <div class="found">
      <div class="poster" id="poster" style="${page.image ? `background-image:url('${esc(page.image)}')` : ""}"></div>
      <div style="flex:1;min-width:0">
        <label class="f" style="margin-top:0">Название</label>
        <div class="row"><input type="text" id="title" value="${esc(p.title)}"><input type="number" id="year" value="${esc(p.year || "")}" placeholder="год" style="width:70px"></div>
        <div class="mut" style="margin-top:4px">${v.audio != null ? `Озвучка: дорожка ${v.audio + 1} (как сейчас в плеере)` : ""}</div>
      </div>
    </div>
    ${videos.length > 1 ? `<label class="f">Видео на странице</label><div class="q" id="vids">${videos.map((x, i) =>
      `<label title="${esc(x.base)}"><input type="radio" name="v" value="${i}" ${i ? "" : "checked"}><span>${esc(new URL(x.base).pathname.split("/").pop())}${x.hls ? " · плеер" : ""}</span></label>`).join("")}</div>` : ""}
    <label class="f">Качество</label><div class="q" id="qs"><span class="mut">проверяю…</span></div>
    <details><summary>Сериал / описание</summary>
      <label class="f">Сериал, сезон, серия</label>
      <div class="grid"><input type="text" id="series" placeholder="название сериала"><input type="number" id="season" placeholder="сезон"><input type="number" id="episode" placeholder="серия"></div>
      <label class="f">Описание</label><textarea id="desc">${esc(p.description)}</textarea>
    </details>
    <button class="acc big" id="go" disabled>⬇ Качать в hplayer</button>
    <div id="msg" class="mut" style="margin-top:6px"></div>`;
  $("go").onclick = startGrab;
  const vids = $("vids");
  if (vids) vids.onchange = () => loadQualities(videos[+document.querySelector("input[name=v]:checked").value]);
  loadQualities(v);
}

async function loadQualities(v) {
  $("qs").innerHTML = `<span class="mut">проверяю…</span>`;
  $("go").disabled = true;
  try {
    probe = await api("/api/grab/probe", { url: v.url, referer: v.referer });
  } catch (e) {
    $("qs").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
    return;
  }
  if (!probe.variants.length) { $("qs").innerHTML = `<span class="bad">CDN не отдал файл (ссылка протухла? обнови страницу)</span>`; return; }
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
  $("msg").textContent = "Отправляю…";
  const meta = {
    title, year: $("year").value, description: $("desc").value.trim(),
    series: $("series").value.trim(), season: $("season").value, episode: $("episode").value,
    audio: v.audio,
  };
  try {
    const r = await api("/api/grab", { url: q.url, referer: v.referer, page: tab.url, meta, poster: await posterDataUrl(page.image) });
    $("msg").textContent = r.created ? "Качается. Смотреть можно, как только появится в библиотеке (через пару секунд)." : "Уже качается, ссылку обновил.";
    loadJobs();
  } catch (e) {
    $("msg").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
    $("go").disabled = false;
  }
}

// ---------------------------------------------------------------- series: add the whole show
async function loadSeries(data) {
  $("seriesBox").hidden = false;
  let pl;
  try {
    pl = await api("/api/playlist", { embed: data.embed, page: tab.url });
  } catch (e) {
    $("seriesBody").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
    return;
  }
  if (pl.kind !== "series") { $("seriesBox").hidden = true; return; }
  const eps = [];   // flat watch order
  const voiceCount = new Map();
  let cur = null;
  for (const s of pl.seasons) for (const e of s.episodes) {
    eps.push({ season: s.season, episode: e.episode, title: e.title });
    for (const v of e.voices) {
      voiceCount.set(v.title, (voiceCount.get(v.title) || 0) + 1);
      if (data.current && v.data === data.current) cur = { season: s.season, episode: e.episode, voice: v.title };
    }
  }
  const voices = [...voiceCount.entries()].sort((a, b) => b[1] - a[1]);
  const name = parseTitle(page).title.replace(/\s*\([^)]*сезон[^)]*\)\s*/i, " ").replace(/\s+\d+\s*сезон.*$/i, "").trim();
  $("seriesBody").innerHTML = `
    <div class="mut">${pl.seasons.length} сез., ${eps.length} серий. В hplayer появятся все серии (серые); серия качается, когда её включаешь или плеер на неё перелистывает.</div>
    <label class="f">Название сериала</label><input type="text" id="sName" value="${esc(name)}">
    <label class="f">Озвучка</label><select id="sVoice">${voices.map(([t, n]) =>
      `<option ${cur ? (t === cur.voice ? "selected" : "") : ""} value="${esc(t)}">${esc(t)} · ${n} сер.</option>`).join("")}</select>
    <label class="f">Качество</label><select id="sQ"><option>1080</option><option>720</option><option>480</option></select>
    <button class="acc big" id="sAdd">➕ Добавить сериал в hplayer</button>
    <div id="sMsg" class="mut" style="margin-top:6px"></div>`;
  $("sAdd").onclick = async () => {
    $("sAdd").disabled = true;
    $("sMsg").textContent = "Добавляю…";
    try {
      const r = await api("/api/series/add", {
        embed: data.embed, page: tab.url, name: $("sName").value.trim() || name, voice: $("sVoice").value,
        quality: +$("sQ").value, description: parseTitle(page).description, poster: await posterDataUrl(page.image),
      });
      $("sMsg").textContent = `Готово: ${r.episodes} серий в hplayer. Включай любую на ТВ.`;
      loadJobs();
    } catch (e) {
      $("sMsg").innerHTML = `<span class="bad">${esc(e.message)}</span>`;
      $("sAdd").disabled = false;
    }
  };
}

// ---------------------------------------------------------------- jobs
const STATUS = {
  queued: "в очереди", downloading: "качается", done: "готово", cancelled: "отменено",
  expired: "ссылка протухла: открой фильм и нажми Play, продолжится само", error: "ошибка",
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
          <button data-play ${j.streamable ? "" : "disabled"} title="Включить на ТВ">▶</button>
          ${j.status !== "done" ? `<button data-cancel title="Отменить и удалить">✕</button>` : ""}</div>
        <div class="bar"><i style="width:${(f * 100).toFixed(1)}%"></i></div>
        <div class="mut ${j.status === "error" || j.status === "expired" ? "bad" : ""}">${esc(STATUS[j.status] || j.status)}${j.error && j.status === "error" ? ": " + esc(j.error) : ""}
          · ${j.total ? `${gb(j.have)} / ${gb(j.total)}` : ""}${j.status === "downloading" ? ` · ${(j.speed / 1048576).toFixed(1)} МБ/с` : ""}${eta != null ? ` · ~${eta} мин` : ""}${j.status === "downloading" && !j.total && !j.note ? " · подключаюсь к CDN…" : ""}${j.status === "downloading" && j.total && !j.streamable ? " · скоро можно смотреть" : ""}${j.note ? ` · <span class="bad">${esc(j.note)}</span>` : ""}</div>
      </div>`;
    }).join("") : `<span class="mut">Пусто.</span>`;
    if (queue && queue.items.length) {
      const pad = (n) => String(n).padStart(2, "0");
      $("jobs").innerHTML += `<div class="queue"><div class="t row"><span style="flex:1">В очереди: ${queue.items.slice(0, 6).map((q) =>
        `S${pad(q.season)}E${pad(q.episode)}`).join(", ")}${queue.items.length > 6 ? ` и ещё ${queue.items.length - 6}` : ""}</span>
        <button id="qClear" title="Очистить очередь">✕</button></div>${queue.note ? `<div class="bad">${esc(queue.note)}</div>` : ""}</div>`;
      $("qClear").onclick = async () => { await api("/api/queue/clear", {}); loadJobs(); };
    }
    if (series && series.length) {
      $("jobs").innerHTML += `<div class="queue"><h3>Сериалы в hplayer</h3>${series.map((s) =>
        `<div class="row" data-sid="${esc(s.id)}"><span style="flex:1">${esc(s.name)} <span class="mut">· ${esc(s.voice || "")} · ${s.quality}p · скачано ${s.downloaded}/${s.episodes}</span>${s.note ? `<div class="bad">${esc(s.note)}</div>` : ""}</span>
          ${s.page ? `<a href="${esc(s.page)}" target="_blank" title="Открыть источник">↗</a>` : ""}
          <button data-srm title="Убрать сериал (скачанные серии останутся)">✕</button></div>`).join("")}</div>`;
    }
    if (items.some((j) => j.status === "downloading" || j.status === "queued") || (queue && queue.items.length)) jobsTimer = setTimeout(loadJobs, 1500);
  } catch (e) {
    $("dot").classList.remove("on");
    $("jobs").innerHTML = `<span class="bad">hplayer недоступен (${esc(SERVER)}). Запусти: <code>./hplayer start</code></span>`;
    jobsTimer = setTimeout(loadJobs, 3000);
  }
}

$("jobs").addEventListener("click", async (e) => {
  const srow = e.target.closest("[data-sid]");
  if (srow && e.target.matches("[data-srm]")) {
    if (!confirm("Убрать сериал из hplayer? Скачанные серии останутся.")) return;
    await api("/api/series/remove", { id: srow.dataset.sid }).catch((err) => alert(err.message));
    return loadJobs();
  }
  const row = e.target.closest(".job"); if (!row) return;
  if (e.target.matches("[data-cancel]")) {
    if (!confirm("Отменить загрузку и удалить скачанное?")) return;
    await api("/api/grab/cancel", { key: row.dataset.key }).catch((err) => alert(err.message));
    loadJobs();
  } else if (e.target.matches("[data-play]")) {
    const id = row.dataset.id;
    try {
      const { tv } = await api("/api/remote/status");
      if (tv && tv.age < 6) await api("/api/remote/cmd", { cmd: "play", id });
      else await api("/api/tv/open", { path: "/#play/" + encodeURIComponent(id) });
      e.target.textContent = "✓";
    } catch (err) { alert("ТВ: " + err.message); }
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
  if (tab) loadCapture();
  chrome.storage.session.onChanged.addListener((ch) => { if (tab && ch["tab:" + tab.id] && !videos.length) loadCapture(); });
})();
