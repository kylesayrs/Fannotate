const MAX_OPEN = 3;
const jobId = location.pathname.split("/").filter(Boolean).pop();
const $ = (id) => document.getElementById(id);
const panesEl = $("panes");

const state = {
  job: null,
  open: [], // pane keys, in the order they were opened
  hover: null,
  active: null,
  builtFor: null, // segment count the DOM was built for
};

// ---------------------------------------------------------------- helpers
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function inline(s) {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>");
}

function markdown(text) {
  return escapeHtml(text.trim())
    .split(/\n\s*\n/)
    .map((block) => {
      // Consecutive "- " lines become a list; other runs of lines become a paragraph.
      const out = [];
      let run = [], bullets = false;
      const flush = () => {
        if (!run.length) return;
        out.push(bullets ? `<ul>${run.map((l) => `<li>${inline(l)}</li>`).join("")}</ul>` : `<p>${run.map(inline).join("<br>")}</p>`);
        run = [];
      };
      for (const line of block.split("\n")) {
        const isBullet = /^\s*[-*•]\s+/.test(line);
        if (isBullet !== bullets) { flush(); bullets = isBullet; }
        run.push(isBullet ? line.replace(/^\s*[-*•]\s+/, "") : line);
      }
      flush();
      return out.join("");
    })
    .join("");
}

function fmtTime(t) {
  if (t == null || !isFinite(t)) return "–:––";
  const m = Math.floor(t / 60);
  const s = Math.floor(t % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

function fmtTokens(n) {
  return n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : `${n}`;
}

// ---------------------------------------------------------------- panes
function paneDefs(job) {
  const defs = job.kind === "audio"
    ? [{ key: "audio", title: "Audio" }, { key: "transcription", title: "Transcription" }]
    : [{ key: "original", title: "Original" }];
  if (job.panes.includes("translation")) defs.push({ key: "translation", title: `Translation · ${job.target_language}` });
  if (job.panes.includes("annotation")) defs.push({ key: "annotation", title: "Annotation" });
  return defs;
}

function build() {
  const job = state.job;
  const defs = paneDefs(job);
  if (!state.open.length) state.open = defs.slice(0, MAX_OPEN).map((d) => d.key);
  panesEl.innerHTML = "";
  for (const def of defs) {
    const pane = document.createElement("section");
    pane.className = "pane";
    pane.dataset.pane = def.key;
    pane.innerHTML = `
      <header class="pane-head">
        <button class="pane-toggle" title="Collapse" aria-label="Collapse ${escapeHtml(def.title)}">‹</button>
        <h2>${escapeHtml(def.title)}</h2>
        <span class="pane-count"></span>
      </header>
      <div class="pane-body"></div>`;
    pane.querySelector(".pane-head").addEventListener("click", () => togglePane(def.key));
    panesEl.append(pane);
    const body = pane.querySelector(".pane-body");
    if (def.key === "audio") buildAudio(body);
    else body.append(buildList(def.key));
  }
  state.builtFor = job.segments.length;
  applyOpen();
  fillAll();
}

function buildList(key) {
  const segs = state.job.segments;
  const scroller = document.createElement("div");
  scroller.className = "scroller";
  if (key === "original") {
    // Flowing text that keeps the source's line and paragraph breaks.
    const flow = document.createElement("div");
    flow.className = "flow";
    let p = document.createElement("p");
    segs.forEach((seg, i) => {
      if (i > 0 && seg.brk === 2) { flow.append(p); p = document.createElement("p"); }
      else if (i > 0 && seg.brk === 1) p.append(document.createElement("br"));
      else if (i > 0) p.append(" ");
      const span = document.createElement("span");
      span.className = "seg";
      span.dataset.seg = i;
      span.textContent = seg.text;
      p.append(span);
    });
    flow.append(p);
    scroller.append(flow);
    return scroller;
  }
  segs.forEach((seg, i) => {
    const row = document.createElement("div");
    row.className = "seg row" + (seg.brk === 2 && i > 0 ? " para" : "");
    row.dataset.seg = i;
    if (key === "transcription") {
      row.innerHTML = `<span class="ts">${fmtTime(seg.start)}</span><span class="txt"></span>`;
      row.querySelector(".txt").textContent = seg.text;
    } else if (key === "annotation") {
      row.innerHTML = `<div class="quote"><span class="num">${i + 1}</span><span class="src"></span></div><div class="note"></div>`;
      row.querySelector(".src").textContent = seg.text;
    } else {
      row.innerHTML = `<span class="num">${i + 1}</span><span class="txt"></span>`;
    }
    scroller.append(row);
  });
  return scroller;
}

function fill(pane, i) {
  const job = state.job;
  const el = panesEl.querySelector(`[data-pane="${pane}"] .scroller [data-seg="${i}"]`);
  if (!el) return;
  const text = job.outputs[pane]?.[i];
  const error = job.errors[pane]?.[i];
  const target = el.querySelector(pane === "annotation" ? ".note" : ".txt");
  el.classList.toggle("pending", text == null && error == null);
  el.classList.toggle("failed", error != null && text == null);
  if (text != null) target.innerHTML = pane === "annotation" ? markdown(text) : escapeHtml(text);
  else if (error != null) target.textContent = `⚠ ${error}`;
  else target.innerHTML = `<span class="skeleton"></span>`;
}

function fillAll() {
  for (const pane of state.job.panes) {
    state.job.segments.forEach((_, i) => fill(pane, i));
    updateCount(pane);
  }
}

function updateCount(pane) {
  const el = panesEl.querySelector(`[data-pane="${pane}"] .pane-count`);
  if (!el) return;
  const done = (state.job.outputs[pane] || []).filter((x) => x != null).length;
  const failed = (state.job.errors[pane] || []).filter((x) => x != null).length;
  const n = state.job.segments.length;
  el.textContent = done + failed < n ? `${done}/${n}` : failed ? `${failed} failed` : "";
  el.classList.toggle("bad", failed > 0);
}

function togglePane(key) {
  if (state.open.includes(key)) {
    state.open = state.open.filter((k) => k !== key);
  } else {
    state.open.push(key);
    while (state.open.length > MAX_OPEN) state.open.shift(); // collapse the pane opened longest ago
  }
  applyOpen();
}

function applyOpen() {
  panesEl.querySelectorAll(".pane").forEach((pane) => {
    const open = state.open.includes(pane.dataset.pane);
    pane.classList.toggle("collapsed", !open);
    const btn = pane.querySelector(".pane-toggle");
    btn.textContent = open ? "‹" : "›";
    btn.title = open ? "Collapse" : "Expand";
  });
  const seg = state.hover ?? state.active;
  if (seg != null) scrollPanesTo(seg, null, false);
}

// ---------------------------------------------------------------- hover / highlight sync
function setClass(cls, from, to) {
  if (from != null) panesEl.querySelectorAll(`[data-seg="${from}"]`).forEach((el) => el.classList.remove(cls));
  if (to != null) panesEl.querySelectorAll(`[data-seg="${to}"]`).forEach((el) => el.classList.add(cls));
}

function ensureVisible(scroller, el, smooth) {
  const box = scroller.getBoundingClientRect();
  const r = el.getBoundingClientRect();
  if (r.top >= box.top + 8 && r.bottom <= box.bottom - 8) return;
  const offset = r.top - box.top - Math.max(16, (box.height - r.height) / 3);
  scroller.scrollTo({ top: scroller.scrollTop + offset, behavior: smooth ? "smooth" : "auto" });
}

function scrollPanesTo(i, exceptPane, smooth = true) {
  panesEl.querySelectorAll(".pane:not(.collapsed)").forEach((pane) => {
    if (pane === exceptPane) return;
    const scroller = pane.querySelector(".scroller");
    const el = scroller?.querySelector(`[data-seg="${i}"]`);
    if (el) ensureVisible(scroller, el, smooth);
  });
}

let hoverTimer = null;
panesEl.addEventListener("mouseover", (e) => {
  const el = e.target.closest("[data-seg]");
  if (!el) return;
  const i = Number(el.dataset.seg);
  if (i === state.hover) return;
  setClass("hl", state.hover, i);
  state.hover = i;
  clearTimeout(hoverTimer);
  const pane = el.closest(".pane");
  hoverTimer = setTimeout(() => scrollPanesTo(i, pane), 120);
});
panesEl.addEventListener("mouseleave", () => {
  clearTimeout(hoverTimer);
  setClass("hl", state.hover, null);
  state.hover = null;
});
panesEl.addEventListener("click", (e) => {
  const el = e.target.closest(".scroller [data-seg], .region");
  if (!el || !audio || getSelection().toString()) return;
  playSegment(Number(el.dataset.seg));
});

// ---------------------------------------------------------------- audio
let audio = null;

function buildAudio(body) {
  const segs = state.job.segments;
  body.classList.add("audio-body");
  body.innerHTML = `
    <div class="player">
      <audio preload="metadata" src="/api/jobs/${jobId}/media"></audio>
      <div class="controls">
        <button class="play round" title="Play (space)" aria-label="Play">▶</button>
        <span class="time"><span class="cur">0:00</span> / <span class="dur">–:––</span></span>
        <span class="spacer"></span>
        <button class="mute" title="Mute" aria-label="Mute">🔊</button>
        <input class="volume" type="range" min="0" max="1" step="0.01" value="1" aria-label="Volume">
        <select class="rate" aria-label="Playback speed">
          <option value="0.5">0.5×</option><option value="0.75">0.75×</option><option value="1" selected>1×</option>
          <option value="1.25">1.25×</option><option value="1.5">1.5×</option><option value="2">2×</option>
        </select>
      </div>
      <div class="timeline" title="Click or drag to seek">
        <div class="regions"></div>
        <div class="played"></div>
        <div class="playhead"></div>
      </div>
    </div>
    <div class="scroller"></div>`;

  audio = body.querySelector("audio");
  const play = body.querySelector(".play");
  const timeline = body.querySelector(".timeline");
  const regions = body.querySelector(".regions");
  const scroller = body.querySelector(".scroller");

  segs.forEach((seg, i) => {
    const row = document.createElement("div");
    row.className = "seg row clip" + (seg.brk === 2 && i > 0 ? " para" : "");
    row.dataset.seg = i;
    row.innerHTML = `<span class="num">${i + 1}</span><button class="mini" aria-label="Play line ${i + 1}">▶</button>
      <span class="range">${fmtTime(seg.start)} – ${fmtTime(seg.end)}</span><span class="bar"><span></span></span>`;
    scroller.append(row);
  });

  const layoutRegions = () => {
    const d = audio.duration || segs.at(-1)?.end || 1;
    regions.innerHTML = "";
    segs.forEach((seg, i) => {
      if (seg.start == null) return;
      const r = document.createElement("div");
      r.className = "region seg";
      r.dataset.seg = i;
      r.style.left = `${(seg.start / d) * 100}%`;
      r.style.width = `${Math.max(0.3, ((seg.end - seg.start) / d) * 100)}%`;
      r.title = `${i + 1}: ${seg.text}`;
      regions.append(r);
    });
    body.querySelector(".dur").textContent = fmtTime(audio.duration);
    if (state.active != null) setClass("active", null, state.active);
  };
  layoutRegions();
  audio.addEventListener("loadedmetadata", layoutRegions);

  play.addEventListener("click", () => (audio.paused ? audio.play() : audio.pause()));
  audio.addEventListener("play", () => { play.textContent = "❚❚"; play.setAttribute("aria-label", "Pause"); });
  audio.addEventListener("pause", () => { play.textContent = "▶"; play.setAttribute("aria-label", "Play"); });

  const vol = body.querySelector(".volume");
  const mute = body.querySelector(".mute");
  vol.addEventListener("input", () => { audio.volume = Number(vol.value); audio.muted = false; });
  mute.addEventListener("click", () => (audio.muted = !audio.muted));
  audio.addEventListener("volumechange", () => {
    mute.textContent = audio.muted || audio.volume === 0 ? "🔇" : audio.volume < 0.5 ? "🔉" : "🔊";
    vol.value = audio.muted ? 0 : audio.volume;
  });
  body.querySelector(".rate").addEventListener("change", (e) => (audio.playbackRate = Number(e.target.value)));

  // Seek by clicking/dragging the timeline background (clicking a region plays that line instead).
  let dragging = false;
  const seekTo = (e) => {
    const box = timeline.getBoundingClientRect();
    const frac = Math.min(1, Math.max(0, (e.clientX - box.left) / box.width));
    if (isFinite(audio.duration)) audio.currentTime = frac * audio.duration;
  };
  timeline.addEventListener("pointerdown", (e) => {
    if (e.target.classList.contains("region")) return;
    dragging = true;
    timeline.setPointerCapture(e.pointerId);
    seekTo(e);
  });
  timeline.addEventListener("pointermove", (e) => dragging && seekTo(e));
  timeline.addEventListener("pointerup", () => (dragging = false));

  const played = body.querySelector(".played");
  const head = body.querySelector(".playhead");
  const starts = segs.map((s) => s.start ?? 0);
  audio.addEventListener("timeupdate", () => {
    const t = audio.currentTime;
    const frac = isFinite(audio.duration) ? (t / audio.duration) * 100 : 0;
    played.style.width = head.style.left = `${frac}%`;
    body.querySelector(".cur").textContent = fmtTime(t);

    // Binary search for the segment containing t.
    let lo = 0, hi = starts.length - 1, idx = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (starts[mid] <= t) { idx = mid; lo = mid + 1; } else hi = mid - 1;
    }
    if (idx >= 0 && segs[idx].end != null && t > segs[idx].end + 0.75) idx = -1;
    if (idx !== (state.active ?? -1)) setActive(idx < 0 ? null : idx);
    if (state.active != null) {
      const s = segs[state.active];
      const p = Math.min(1, Math.max(0, (t - s.start) / Math.max(0.01, s.end - s.start)));
      const bar = scroller.querySelector(`[data-seg="${state.active}"] .bar span`);
      if (bar) bar.style.width = `${p * 100}%`;
    }
  });

  $("follow-wrap").hidden = false;
  document.addEventListener("keydown", (e) => {
    if (e.code !== "Space" || e.target.closest("input, textarea, select, button")) return;
    e.preventDefault();
    audio.paused ? audio.play() : audio.pause();
  });
}

function setActive(i) {
  const prev = state.active;
  if (prev != null) {
    const bar = panesEl.querySelector(`[data-pane="audio"] [data-seg="${prev}"] .bar span`);
    if (bar) bar.style.width = "0";
  }
  setClass("active", prev, i);
  state.active = i;
  if (i != null && $("follow").checked && !audio.paused && state.hover == null) scrollPanesTo(i, null);
}

function playSegment(i) {
  const seg = state.job.segments[i];
  if (!audio || seg?.start == null) return;
  audio.currentTime = seg.start;
  audio.play();
}

// ---------------------------------------------------------------- status
function renderStatus() {
  const job = state.job;
  document.title = `${job.filename} · Fannotate`;
  $("doc-title").textContent = job.filename + (job.detected_language ? ` (${job.detected_language})` : "");
  const status = $("status");
  status.dataset.state = job.status;
  $("status-text").textContent = job.status === "done" ? "Complete" : job.message || job.status;
  $("banner").hidden = job.status !== "error";
  if (job.status === "error") $("banner").textContent = job.message;
  renderUsage(job.usage);
}

function renderUsage(u) {
  if (!u || !u.requests) return ($("usage").textContent = "");
  const totalIn = u.input + u.cache_read + u.cache_write;
  const hit = totalIn ? Math.round((u.cache_read / totalIn) * 100) : 0;
  $("usage").textContent = `${u.requests} calls · in ${fmtTokens(totalIn)} (${hit}% cached) · out ${fmtTokens(u.output)}`;
}

// ---------------------------------------------------------------- events
function connect() {
  const es = new EventSource(`/api/jobs/${jobId}/events`);
  es.onmessage = (msg) => {
    const ev = JSON.parse(msg.data);
    const job = state.job;
    switch (ev.type) {
      case "snapshot":
        state.job = ev.job;
        renderStatus();
        if (ev.job.segments.length) {
          if (state.builtFor !== ev.job.segments.length) build();
          else fillAll();
        }
        if (["done", "error"].includes(ev.job.status)) es.close();
        break;
      case "status":
        Object.assign(job, { status: ev.status, stage: ev.stage, message: ev.message });
        renderStatus();
        break;
      case "segments":
        job.segments = ev.segments;
        job.detected_language = ev.detected_language;
        for (const p of job.panes) {
          job.outputs[p] = Array(ev.segments.length).fill(null);
          job.errors[p] = Array(ev.segments.length).fill(null);
        }
        build();
        renderStatus();
        break;
      case "item":
        job.outputs[ev.pane][ev.seg] = ev.text;
        fill(ev.pane, ev.seg);
        updateCount(ev.pane);
        renderUsage(ev.usage);
        break;
      case "item_error":
        job.errors[ev.pane][ev.seg] = ev.error;
        fill(ev.pane, ev.seg);
        updateCount(ev.pane);
        break;
      case "done":
        job.status = "done";
        job.usage = ev.usage;
        renderStatus();
        es.close();
        break;
      case "error":
        Object.assign(job, { status: "error", message: ev.message });
        renderStatus();
        es.close();
        break;
    }
  };
  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) {
      $("status-text").textContent = "Disconnected — retrying…";
      setTimeout(connect, 3000);
    }
  };
}

fetch(`/api/jobs/${jobId}`).then((r) => {
  if (r.status === 404) {
    $("banner").hidden = false;
    $("banner").textContent = "No such job.";
    $("status-text").textContent = "Not found";
  } else connect();
});
