const BASE = document.documentElement.dataset.base; // path the app is mounted at, e.g. "/fannotate"
const MAX_OPEN = 3;
const jobId = location.pathname.split("/").filter(Boolean).pop();
const $ = (id) => document.getElementById(id);
const panesEl = $("panes");

const state = {
  job: null,
  open: [], // pane keys, in the order they were opened
  hover: null,
  active: null,
  current: null, // mobile: key of the one pane on screen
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
  if (job.panes.includes("annotation")) defs.push({ key: "annotation", title: `Annotation · ${job.annotation_language || job.target_language}` });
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
  buildTabs(defs);
  applyOpen();
  fillAll();
  if (mobile.matches) showPane(state.current, false);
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
  synced = null; // line heights change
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
  const done = (state.job.outputs[pane] || []).filter((x) => x != null).length;
  const failed = (state.job.errors[pane] || []).filter((x) => x != null).length;
  const n = state.job.segments.length;
  // On the pane's header (desktop) and on its tab (mobile).
  document.querySelectorAll(`[data-pane="${pane}"] .pane-count, [data-tab="${pane}"] .pane-count`).forEach((el) => {
    el.textContent = done + failed < n ? `${done}/${n}` : failed ? `${failed} failed` : "";
    el.classList.toggle("bad", failed > 0);
  });
}

function togglePane(key) {
  if (state.open.includes(key)) {
    state.open = state.open.filter((k) => k !== key);
  } else {
    state.open.push(key);
    while (state.open.length > MAX_OPEN) state.open.shift(); // collapse the pane opened longest ago
  }
  const anchor = alignAnchor(key);
  applyOpen();
  // Opening or closing a pane changes the others' widths (so their line wrapping): line every open
  // pane up again on the anchor line, at the height it had before. Panes animate their width
  // (.pane flex transition), so line up now and again as each pane's animation ends.
  pendingAnchor = anchor;
  clearTimeout(anchorTimer);
  if (!anchor) return;
  realign();
  anchorTimer = setTimeout(() => { realign(); pendingAnchor = null; }, 1000);
}
let pendingAnchor = null, anchorTimer = null;
const realign = () => pendingAnchor && alignPanesOn(pendingAnchor.i, pendingAnchor.y, null, false);
panesEl.addEventListener("transitionend", (e) => {
  if (e.target.classList?.contains("pane") && e.propertyName.startsWith("flex")) realign();
});

// Before panes open or close: which line to keep lined up, and at what height on screen.
// The reference is an open pane other than the one being toggled, the audio pane last.
function alignAnchor(toggled) {
  const refs = [...panesEl.querySelectorAll(".pane:not(.collapsed)")]
    .filter((p) => p.dataset.pane !== toggled && state.open.includes(p.dataset.pane))
    .sort((a, b) => (a.dataset.pane === "audio") - (b.dataset.pane === "audio"));
  const scroller = refs[0]?.querySelector(".scroller");
  if (!scroller) return null;
  const box = scroller.getBoundingClientRect();
  const mid = box.top + box.height / 2;
  const playing = audio != null && !audio.paused;
  let i = playing ? state.active : state.hover ?? state.active;
  if (i == null) {
    // Nothing playing or hovered: the line nearest the middle of the reference pane.
    let best = Infinity;
    scroller.querySelectorAll("[data-seg]").forEach((el) => {
      const r = el.getBoundingClientRect();
      const d = Math.abs(r.top + r.height / 2 - mid);
      if (d < best) { best = d; i = Number(el.dataset.seg); }
    });
  }
  const el = i == null ? null : scroller.querySelector(`[data-seg="${i}"]`);
  if (!el) return null;
  if (playing) return { i, y: mid }; // playback keeps its line in the middle
  const r = el.getBoundingClientRect();
  const y = r.top + r.height / 2;
  return { i, y: y >= box.top && y <= box.bottom ? y : mid };
}

function applyOpen() {
  panesEl.querySelectorAll(".pane").forEach((pane) => {
    // Mobile has no collapsed panes: they are all laid out side by side, one screen wide each.
    const open = mobile.matches || state.open.includes(pane.dataset.pane);
    pane.classList.toggle("collapsed", !open);
    const btn = pane.querySelector(".pane-toggle");
    btn.textContent = open ? "‹" : "›";
    btn.title = open ? "Collapse" : "Expand";
  });
}

// ---------------------------------------------------------------- mobile: one pane at a time
// #panes becomes a horizontal scroll-snap strip (see style.css), so swiping is native scrolling.
// Keep this query the same as the one in style.css.
const mobile = matchMedia("(max-width: 800px), (pointer: coarse) and (max-height: 500px)");
const tabsEl = $("pane-tabs");
const paneList = () => [...panesEl.querySelectorAll(".pane")];

function buildTabs(defs) {
  if (!defs.some((d) => d.key === state.current)) state.current = defs[0].key;
  tabsEl.innerHTML = `<div class="tab-strip"></div>`;
  for (const def of defs) {
    const tab = document.createElement("button");
    tab.className = "pane-tab";
    tab.dataset.tab = def.key;
    tab.innerHTML = `${escapeHtml(def.title.split(" · ")[0])}<span class="pane-count"></span>`;
    tab.addEventListener("click", () => showPane(def.key));
    tabsEl.firstChild.append(tab);
  }
  if (audio) {
    // The player is in the audio pane, which may be off screen: keep play / pause in reach.
    const play = document.createElement("button");
    play.className = "play round";
    const update = () => {
      play.textContent = audio.paused ? "▶" : "❚❚";
      play.setAttribute("aria-label", audio.paused ? "Play" : "Pause");
    };
    play.addEventListener("click", togglePlayback);
    audio.addEventListener("play", update);
    audio.addEventListener("pause", update);
    update();
    tabsEl.append(play);
  }
  tabsEl.hidden = !mobile.matches;
  markCurrent();
}

function markCurrent() {
  paneList().forEach((p) => (p.inert = mobile.matches && p.dataset.pane !== state.current));
  tabsEl.querySelectorAll(".pane-tab").forEach((tab) => {
    const on = tab.dataset.tab === state.current;
    tab.setAttribute("aria-current", on);
    if (!on) return;
    const strip = tab.parentElement;
    strip.scrollTo({ left: tab.offsetLeft - (strip.clientWidth - tab.offsetWidth) / 2, behavior: "smooth" });
  });
}

function showPane(key, smooth = true) {
  const i = paneList().findIndex((p) => p.dataset.pane === key);
  if (i >= 0) panesEl.scrollTo({ left: i * panesEl.clientWidth, behavior: smooth ? "smooth" : "instant" });
}

// As a swipe starts, scroll the off-screen panes to the line being read, so it is there on arrival.
// `synced` remembers where that left every pane: until the pane on screen is scrolled again there is
// nothing to do, and swiping back and forth doesn't move anything.
let synced = null;
function syncPanes() {
  if (isPlaying()) return void (synced = null); // playback already keeps every pane on its line
  const from = paneList().find((p) => p.dataset.pane === state.current)?.querySelector(".scroller");
  if (!from || (synced && Math.abs(synced.get(from) - from.scrollTop) < 2)) return;
  const box = from.getBoundingClientRect();
  const lines = [...from.querySelectorAll("[data-seg]")].map((el) => ({ i: el.dataset.seg, r: el.getBoundingClientRect() }));
  const starts = ({ r }) => r.top >= box.top - 2 && r.top < box.bottom;
  // The highlighted line if it is on screen, else the first line that starts on screen, else the
  // one that fills the screen.
  const mark = String(state.hover ?? state.active);
  const line = lines.find((l) => l.i === mark && starts(l)) ?? lines.find(starts) ?? lines.findLast(({ r }) => r.top < box.top);
  if (!line) return;
  const offset = Math.max(line.r.top - box.top, 10);
  const scrollers = paneList().map((p) => p.querySelector(".scroller"));
  for (const s of scrollers) {
    const el = s !== from && s.querySelector(`[data-seg="${line.i}"]`);
    if (el) s.scrollTo({ top: s.scrollTop + el.getBoundingClientRect().top - s.getBoundingClientRect().top - offset, behavior: "instant" });
  }
  synced = new Map(scrollers.map((s) => [s, s.scrollTop]));
}

let swiping = null, stripWidth = 0;
panesEl.addEventListener("scroll", () => {
  // After a resize the old scroll position means nothing; the observer below restores the pane.
  if (!mobile.matches || !stripWidth || panesEl.clientWidth !== stripWidth) return;
  if (!swiping) syncPanes();
  clearTimeout(swiping);
  swiping = setTimeout(() => (swiping = null), 150);
  const key = paneList()[Math.round(panesEl.scrollLeft / stripWidth)]?.dataset.pane;
  if (!key || key === state.current) return;
  state.current = key;
  markCurrent();
});
new ResizeObserver(() => {
  if (panesEl.clientWidth === stripWidth) return;
  stripWidth = panesEl.clientWidth;
  synced = null;
  if (mobile.matches) showPane(state.current, false);
}).observe(panesEl);
mobile.addEventListener("change", () => {
  if (state.builtFor == null) return;
  tabsEl.hidden = !mobile.matches;
  setHover(null);
  applyOpen();
  markCurrent();
  if (mobile.matches) showPane(state.current, false);
});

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

// Scroll line i in every open pane (but exceptPane) so its middle sits at height y on screen, so
// the panes line up across. Near the start or end of a list a pane can't scroll that far and the
// line stays where scrolling stops.
function alignPanesOn(i, y, exceptPane = null, smooth = true) {
  panesEl.querySelectorAll(".pane:not(.collapsed)").forEach((pane) => {
    if (pane === exceptPane) return;
    const scroller = pane.querySelector(".scroller");
    const el = scroller?.querySelector(`[data-seg="${i}"]`);
    if (!el) return;
    const box = scroller.getBoundingClientRect();
    const r = el.getBoundingClientRect();
    // A line taller than the pane is aligned to the pane's top instead, so its start stays visible.
    const offset = r.height < box.height ? r.top + r.height / 2 - y : r.top - box.top - 16;
    scroller.scrollTo({ top: scroller.scrollTop + offset, behavior: smooth ? "smooth" : "auto" });
  });
}

// Playback: line i goes to the middle of the text panes. The audio pane's list starts lower
// (below the player), so it uses the same height rather than its own middle.
function centerPanesOn(i, smooth = true) {
  const scrollers = [...panesEl.querySelectorAll(".pane:not(.collapsed) .scroller")];
  const ref = scrollers.find((s) => !s.closest('[data-pane="audio"]')) ?? scrollers[0];
  if (!ref) return;
  const box = ref.getBoundingClientRect();
  alignPanesOn(i, box.top + box.height / 2, null, smooth);
}

// Hover: the other panes line up line i with the hovered line, which stays put under the pointer.
function alignWithHovered(i, pane) {
  const el = pane?.querySelector(`.scroller [data-seg="${i}"]`);
  if (!el) return;
  const r = el.getBoundingClientRect();
  alignPanesOn(i, r.top + r.height / 2, pane);
}

// Any playback, full or a single line: it owns scrolling, so hovering doesn't scroll during it.
const isPlaying = () => audio != null && !audio.paused;

// While any playback runs, keep the playing line centred in every pane, hovering or not.
// Returns whether audio is playing.
function followPlayback(i) {
  if (!audio || audio.paused) return false;
  if (i == null) return true;
  centerPanesOn(i);
  return true;
}

// "Scroll on hover" only decides whether hovering a line scrolls the other panes to line up with it.
const scrollOnHover = $("scroll-on-hover");
scrollOnHover.checked = localStorage.getItem("fannotate.scrollOnHover") === "1";
scrollOnHover.addEventListener("change", () => {
  localStorage.setItem("fannotate.scrollOnHover", scrollOnHover.checked ? "1" : "0");
  if (!scrollOnHover.checked) clearTimeout(hoverTimer);
});

let hoverTimer = null;
function setHover(i, pane) {
  if (i === state.hover) return;
  setClass("hl", state.hover, i);
  state.hover = i;
  clearTimeout(hoverTimer);
  // While audio plays, playback owns scrolling: hovering only highlights.
  if (i != null && scrollOnHover.checked && !isPlaying())
    hoverTimer = setTimeout(() => scrollOnHover.checked && !isPlaying() && alignWithHovered(i, pane), 120);
}
panesEl.addEventListener("mouseover", (e) => {
  if (mobile.matches) return; // touch screens fake a hover on tap; taps are handled as clicks
  // The audio pane only shows highlights; hovering it is not an input.
  const el = e.target.closest('.pane:not([data-pane="audio"]) [data-seg]');
  setHover(el ? Number(el.dataset.seg) : null, el?.closest(".pane"));
});
panesEl.addEventListener("mouseleave", () => setHover(null));
panesEl.addEventListener("click", (e) => {
  const el = e.target.closest(".scroller [data-seg]");
  if (!el || getSelection().toString()) return;
  if (!audio) {
    // No hovering on mobile: tapping a line highlights it in every pane, tapping it again clears it.
    if (mobile.matches) {
      const i = Number(el.dataset.seg);
      setClass("hl", state.hover, state.hover === i ? null : i);
      state.hover = state.hover === i ? null : i;
      synced = null;
    }
    return;
  }
  // Don't leave focus on a line's ▶ button, or space would replay the line instead of the whole audio.
  if (document.activeElement?.closest?.(".mini")) document.activeElement.blur();
  playSegment(Number(el.dataset.seg));
});

// ---------------------------------------------------------------- audio
let audio = null;

function buildAudio(body) {
  const segs = state.job.segments;
  body.classList.add("audio-body");
  body.innerHTML = `
    <div class="player">
      <audio preload="metadata" src="${BASE}/api/jobs/${jobId}/media"></audio>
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
      <div class="timeline" title="Click to jump to the nearest line">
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

  play.addEventListener("click", togglePlayback);
  audio.addEventListener("play", () => {
    play.textContent = "❚❚";
    play.setAttribute("aria-label", "Pause");
    if (stopAt != null) watchStop();
    else clearTimeout(hoverTimer);
    syncActive();
    followPlayback(state.active);
  });
  audio.addEventListener("pause", () => {
    play.textContent = "▶";
    play.setAttribute("aria-label", "Play");
    stopAt = null;
  });

  const vol = body.querySelector(".volume");
  const mute = body.querySelector(".mute");
  vol.addEventListener("input", () => { audio.volume = Number(vol.value); audio.muted = false; });
  mute.addEventListener("click", () => (audio.muted = !audio.muted));
  audio.addEventListener("volumechange", () => {
    mute.textContent = audio.muted || audio.volume === 0 ? "🔇" : audio.volume < 0.5 ? "🔉" : "🔊";
    vol.value = audio.muted ? 0 : audio.volume;
  });
  body.querySelector(".rate").addEventListener("change", (e) => (audio.playbackRate = Number(e.target.value)));

  // Clicking (or dragging along) the timeline jumps to the start of the nearest line,
  // without starting or stopping playback.
  let dragging = false, jumped = null;
  const nearestSeg = (t) => {
    let best = null, bestDist = Infinity;
    segs.forEach((seg, i) => {
      if (seg.start == null) return;
      const end = seg.end ?? seg.start;
      const dist = t < seg.start ? seg.start - t : t > end ? t - end : 0;
      if (dist < bestDist) { best = i; bestDist = dist; }
    });
    return best;
  };
  const jumpTo = (e) => {
    const box = timeline.getBoundingClientRect();
    const frac = Math.min(1, Math.max(0, (e.clientX - box.left) / box.width));
    const d = isFinite(audio.duration) ? audio.duration : segs.at(-1)?.end;
    const i = d ? nearestSeg(frac * d) : null;
    if (i == null || i === jumped) return;
    jumped = i;
    if (stopAt != null && !audio.paused) return playSegment(i); // keep playing single lines
    audio.currentTime = segs[i].start;
    if (audio.paused) setActive(i); // show the line now; timeupdate keeps it in sync after
    if (!followPlayback(i)) scrollPanesTo(i, null);
  };
  timeline.addEventListener("pointerdown", (e) => {
    dragging = true;
    jumped = null;
    timeline.setPointerCapture(e.pointerId);
    jumpTo(e);
  });
  timeline.addEventListener("pointermove", (e) => dragging && jumpTo(e));
  timeline.addEventListener("pointerup", () => (dragging = false));

  const played = body.querySelector(".played");
  const head = body.querySelector(".playhead");
  const starts = segs.map((s) => s.start ?? 0);
  const syncActive = () => {
    // Binary search for the segment containing the current time.
    const t = audio.currentTime;
    let lo = 0, hi = starts.length - 1, idx = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (starts[mid] <= t) { idx = mid; lo = mid + 1; } else hi = mid - 1;
    }
    if (idx >= 0 && segs[idx].end != null && t > segs[idx].end + 0.75) idx = -1;
    if (idx !== (state.active ?? -1)) setActive(idx < 0 ? null : idx);
  };
  audio.addEventListener("timeupdate", () => {
    checkStop();
    const t = audio.currentTime;
    const frac = isFinite(audio.duration) ? (t / audio.duration) * 100 : 0;
    played.style.width = head.style.left = `${frac}%`;
    body.querySelector(".cur").textContent = fmtTime(t);
    syncActive();
    if (state.active != null) {
      const s = segs[state.active];
      const p = Math.min(1, Math.max(0, (t - s.start) / Math.max(0.01, s.end - s.start)));
      const bar = scroller.querySelector(`[data-seg="${state.active}"] .bar span`);
      if (bar) bar.style.width = `${p * 100}%`;
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.code !== "Space" || e.target.closest("input, textarea, select, button")) return;
    e.preventDefault();
    togglePlayback();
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
  followPlayback(i);
}

let stopAt = null; // end time while a single line is playing; null during full playback

// Play button / space: play (or pause) the whole recording from the current position.
function togglePlayback() {
  if (!audio.paused) return audio.pause();
  stopAt = null;
  audio.play();
}

// Clicking a line: play just that line, then stop.
function playSegment(i) {
  const segs = state.job.segments;
  const seg = segs[i];
  if (!audio || seg?.start == null) return;
  stopAt = seg.end ?? segs[i + 1]?.start ?? audio.duration;
  audio.currentTime = seg.start;
  if (audio.paused) audio.play();
  else { watchStop(); followPlayback(i); }
}

// Stop single-line playback once it reaches the line's end. Returns true if it stopped.
function checkStop() {
  if (stopAt == null || audio.paused || audio.currentTime < stopAt) return false;
  const end = stopAt;
  audio.pause();
  audio.currentTime = end;
  return true;
}

// Check every frame, since timeupdate fires only ~4×/s; timeupdate also checks, for
// background tabs where frames are throttled.
let stopFrame = null;
function watchStop() {
  cancelAnimationFrame(stopFrame);
  const tick = () => {
    if (stopAt == null || audio.paused || checkStop()) return;
    stopFrame = requestAnimationFrame(tick);
  };
  tick();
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
  const es = new EventSource(`${BASE}/api/jobs/${jobId}/events`);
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

fetch(`${BASE}/api/jobs/${jobId}`).then((r) => {
  if (r.status === 401) {
    location.assign(`${BASE}/login?job=${jobId}`);
  } else if (r.status === 404) {
    $("banner").hidden = false;
    $("banner").textContent = "No such job.";
    $("status-text").textContent = "Not found";
  } else connect();
});
