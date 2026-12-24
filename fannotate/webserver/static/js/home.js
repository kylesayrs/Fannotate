const BASE = document.documentElement.dataset.base; // path the app is mounted at, e.g. "/fannotate"
const AUDIO_EXT = /\.(mp3|wav|flac|ogg|oga|opus|m4a|aac|mp4|webm|weba|amr)$/i;
const LANGUAGES = [
  "English", "Spanish", "French", "German", "Italian", "Portuguese", "Japanese", "Korean",
  "Chinese (Simplified)", "Chinese (Traditional)", "Russian", "Arabic", "Hindi", "Turkish", "Dutch",
  "Polish", "Vietnamese", "Indonesian", "Hebrew",
];
// Languages for generated sources: Gemini Notebook code, label. Codes and levels match LANGUAGES and SCALES in generate.py.
const GEN_LANGUAGES = {
  en: "English", es: "Spanish (Spain)", es_419: "Spanish (Latin America)", fr: "French", de: "German", it: "Italian",
  pt_BR: "Portuguese (Brazil)", pt_PT: "Portuguese (Portugal)", ja: "Japanese", ko: "Korean",
  zh_Hans: "Chinese (Simplified)", zh_Hant: "Chinese (Traditional)", ru: "Russian", ar_eg: "Arabic (Egypt)",
  hi: "Hindi", tr: "Turkish", nl_NL: "Dutch", pl: "Polish", vi: "Vietnamese", id: "Indonesian", he: "Hebrew",
};
const CEFR_LEVELS = ["A1", "A2", "B1", "B2", "C1", "C2"];
const GEN_LEVELS = {
  zh_Hans: [1, 2, 3, 4, 5, 6].map((n) => `HSK ${n}`),
  zh_Hant: [1, 2, 3, 4, 5, 6].map((n) => `TOCFL ${n}`),
  ja: [5, 4, 3, 2, 1].map((n) => `JLPT N${n}`),
  ko: [1, 2, 3, 4, 5, 6].map((n) => `TOPIK ${n}`),
};

const $ = (id) => document.getElementById(id);
const form = $("job-form");
const fileInput = $("file");
const dropzone = $("dropzone");
const paste = $("paste");
const genPrompt = $("generate-prompt");
const genKind = () => form.querySelector("input[name=generate_kind]:checked").value;
const paneEls = [...document.querySelectorAll(".spane:not(.static)")];
let source = "file";
let selected = null; // pane whose options are open

for (const sel of document.querySelectorAll("select[data-languages]")) {
  sel.innerHTML = LANGUAGES.map((l) => `<option${l === sel.dataset.default ? " selected" : ""}>${l}</option>`).join("");
}

const genLanguage = $("generate_language");
const genLevel = $("generate_level");
genLanguage.innerHTML = `<option value="">As in the prompt</option>` +
  Object.entries(GEN_LANGUAGES).map(([code, name]) => `<option value="${code}">${name}</option>`).join("");

// Each language has its own scale (HSK, JLPT, CEFR…). A level from another scale means nothing here, so it is cleared.
function fillLevels() {
  const levels = GEN_LEVELS[genLanguage.value] || CEFR_LEVELS;
  const previous = genLevel.value;
  genLevel.innerHTML = `<option value="">As in the prompt</option>` +
    levels.map((l, i) => `<option value="${l}">${l}${i === 0 ? " (easiest)" : i === levels.length - 1 ? " (hardest)" : ""}</option>`).join("");
  genLevel.value = levels.includes(previous) ? previous : "";
}
fillLevels();
genLanguage.addEventListener("change", fillLevels);

function isAudio(file) {
  return !!file && (file.type.startsWith("audio/") || file.type.startsWith("video/") || AUDIO_EXT.test(file.name));
}

// What the input currently is: "audio", "text", or null when there is nothing yet.
function inputKind() {
  if (source === "file") {
    const file = fileInput.files[0];
    return file ? (isAudio(file) ? "audio" : "text") : null;
  }
  if (source === "paste") return paste.value.trim() ? "text" : null;
  return genPrompt.value.trim() ? genKind() : null;
}

function selectedOption(sel) {
  return sel.options[sel.selectedIndex].textContent;
}

function select(pane) {
  selected = pane;
  refresh();
}

function refresh() {
  const file = fileInput.files[0];
  const kind = inputKind();
  const audio = kind === "audio";

  $("dz-text").innerHTML = file
    ? `<strong>${escapeHtml(file.name)}</strong><br>${audio ? "Audio" : "Text"} · ${(file.size / 1024).toFixed(0)} KB — click to change`
    : `<strong>Drop audio or a text file here</strong><br>or click to choose (mp3, wav, m4a, flac, ogg, txt…)`;
  dropzone.classList.toggle("has-file", !!file);

  // The pane options only apply once there is something to annotate.
  $("panes-field").hidden = !kind;

  // Source
  const research = { auto: "research if needed", none: "no research", fast: "fast research", deep: "deep research" };
  $("sum-source").innerHTML = source === "file" && file
    ? `${audio ? "Audio" : "Text"}<br><span class="sub">${escapeHtml(file.name)}</span>`
    : source === "generate" && kind
      ? `Generated ${audio ? "audio" : "text"}<br><span class="sub">${[GEN_LANGUAGES[genLanguage.value], genLevel.value, research[$("research").value]].filter(Boolean).join(", ")}</span>`
      : kind ? `Text<br><span class="sub">${paste.value.trim().split(/\s+/).length} words</span>` : "";

  // Transcription only exists for audio.
  const transcriptionNA = !audio;
  const on = {
    transcription: !transcriptionNA,
    translation: $("translation_on").checked,
    annotation: $("annotation_on").checked,
  };
  $("sum-transcription").innerHTML = transcriptionNA
    ? ""
    : `From<br><strong>${escapeHtml(
        // Left on auto-detect, a generated source is transcribed in the language it was generated in.
        (source === "generate" && !$("source_language").value && GEN_LANGUAGES[genLanguage.value]) || selectedOption($("source_language")),
      )}</strong>`;
  $("sum-translation").innerHTML = on.translation
    ? `Into<br><strong>${escapeHtml($("target_language").value)}</strong>`
    : "Off";
  const prompt = $("context").value.trim();
  $("sum-annotation").innerHTML = on.annotation
    ? `In<br><strong>${escapeHtml($("annotation_language").value)}</strong>` +
      (prompt ? `<br><span class="sub prompt">“${escapeHtml(prompt)}”</span>` : "")
    : "Off";

  if (selected === "transcription" && transcriptionNA) selected = null;
  for (const el of paneEls) {
    const pane = el.dataset.pane;
    const na = pane === "transcription" && transcriptionNA;
    el.classList.toggle("open", pane === selected);
    el.classList.toggle("off", !on[pane]);
    el.hidden = na;
    el.setAttribute("aria-expanded", String(pane === selected));
    el.tabIndex = na ? -1 : 0;
    el.querySelector(".state").textContent = na ? "" : on[pane] ? "On" : "Off";
  }
  $("target_language").disabled = !on.translation;
  $("annotation_language").disabled = $("context").disabled = !on.annotation;

  $("submit").disabled = !(on.translation || on.annotation || audio);
  $("submit").textContent = source === "generate" ? "Generate & annotate" : "Annotate";
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

document.querySelectorAll(".source-tabs .tab").forEach((tab) =>
  tab.addEventListener("click", () => {
    source = tab.dataset.source;
    document.querySelectorAll(".source-tabs .tab").forEach((t) => t.classList.toggle("active", t === tab));
    document.querySelectorAll("[data-source-panel]").forEach((p) => (p.hidden = p.dataset.sourcePanel !== source));
    showError("");
    refresh();
  }),
);

for (const el of paneEls) {
  // Clicking a pane opens its options; clicking the open pane's header closes them again.
  el.addEventListener("click", (e) => {
    if (el.classList.contains("open")) {
      if (e.target.closest(".spane-head")) select(null);
      return;
    }
    select(el.dataset.pane);
  });
  el.addEventListener("keydown", (e) => {
    if (e.target !== el || (e.key !== "Enter" && e.key !== " ")) return;
    e.preventDefault();
    el.click();
  });
}

fileInput.addEventListener("change", refresh);
form.addEventListener("input", refresh);
form.addEventListener("change", refresh);
["dragenter", "dragover"].forEach((ev) =>
  dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.add("drag"); }),
);
["dragleave", "drop"].forEach((ev) =>
  dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.remove("drag"); }),
);
dropzone.addEventListener("drop", (e) => {
  if (e.dataTransfer.files.length) {
    fileInput.files = e.dataTransfer.files;
    refresh();
  }
});

function setBusy(busy, text) {
  $("submit").disabled = busy;
  $("progress").hidden = !busy;
  if (text) $("progress-text").textContent = text;
}

function showError(msg) {
  $("form-error").textContent = msg || "";
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  showError("");
  const data = new FormData();
  if (source === "generate") {
    if (!genPrompt.value.trim()) return showError("Describe what to generate first.");
    data.append("generate_prompt", genPrompt.value.trim());
    data.append("generate_kind", genKind());
    data.append("research", $("research").value);
    data.append("generate_language", genLanguage.value);
    data.append("generate_level", genLevel.value);
  } else if (source === "file") {
    if (!fileInput.files[0]) return showError("Choose a file first.");
    data.append("file", fileInput.files[0]);
  } else {
    if (!paste.value.trim()) return showError("Paste some text first.");
    data.append("text", paste.value);
  }
  const panes = ["translation", "annotation"].filter((p) => $(`${p}_on`).checked);
  if (!panes.length && inputKind() !== "audio") return showError("Turn on translation or annotation.");
  data.append("panes", panes.join(","));
  data.append("target_language", $("target_language").value);
  data.append("annotation_language", $("annotation_language").value);
  data.append("source_language", $("source_language").value);
  data.append("context", $("context").value.trim());

  setBusy(true, source === "generate" ? "Starting…" : "Uploading…");
  let id;
  try {
    const resp = await fetch(`${BASE}/api/jobs`, { method: "POST", body: data });
    if (resp.status === 401) return location.assign(`${BASE}/login`);
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error((typeof body.detail === "string" && body.detail) || `Upload failed (${resp.status})`);
    id = body.id;
  } catch (err) {
    setBusy(false);
    return showError(err.message);
  }
  waitForSegments(id);
});

// Stay on this page through the initial wait (transcription / segmentation), then hand over to the
// primary view, which streams the line-by-line output as it arrives.
function waitForSegments(id) {
  const es = new EventSource(`${BASE}/api/jobs/${id}/events`);
  const go = () => { es.close(); location.href = `${BASE}/view/${id}`; };
  es.onmessage = (msg) => {
    const ev = JSON.parse(msg.data);
    if (ev.type === "snapshot") {
      if (ev.job.status === "error") return fail(ev.job.message);
      if (ev.job.segments.length) return go();
      setBusy(true, ev.job.message || "Queued…");
    } else if (ev.type === "status") {
      setBusy(true, ev.message);
    } else if (ev.type === "segments" || ev.type === "done") {
      go();
    } else if (ev.type === "error") {
      fail(ev.message);
    }
  };
  const fail = (message) => { es.close(); setBusy(false); showError(message); };
}

async function loadRecent() {
  try {
    const resp = await fetch(`${BASE}/api/jobs`);
    if (!resp.ok) return;
    const jobs = await resp.json();
    if (!jobs.length) return;
    $("recent").hidden = false;
    $("recent-list").innerHTML = jobs
      .slice(0, 10)
      .map((j) => `<li><a href="${BASE}/view/${j.id}"><span class="kind ${j.kind}">${j.generated ? "gen " : ""}${j.kind}</span>${escapeHtml(j.filename)}</a>
        <span class="meta">${j.panes.join(" · ") || "—"}${j.panes.length ? " → " + escapeHtml(j.target_language) : ""} · ${j.status} · ${new Date(j.created * 1000).toLocaleString()}</span></li>`)
      .join("");
  } catch { /* job server down: the form will report it */ }
}

refresh();
loadRecent();
