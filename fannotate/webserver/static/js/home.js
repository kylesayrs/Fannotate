const AUDIO_EXT = /\.(mp3|wav|flac|ogg|oga|opus|m4a|aac|mp4|webm|weba|amr)$/i;

const $ = (id) => document.getElementById(id);
const form = $("job-form");
const fileInput = $("file");
const dropzone = $("dropzone");
const paste = $("paste");
let source = "file";

function isAudio(file) {
  return !!file && (file.type.startsWith("audio/") || file.type.startsWith("video/") || AUDIO_EXT.test(file.name));
}

function refresh() {
  const file = fileInput.files[0];
  const audio = source === "file" && isAudio(file);
  $("transcription-check").hidden = !audio;
  $("source-language-field").hidden = !audio;
  $("dz-text").innerHTML = file
    ? `<strong>${escapeHtml(file.name)}</strong><br>${audio ? "Audio" : "Text"} · ${(file.size / 1024).toFixed(0)} KB — click to change`
    : `<strong>Drop audio or a text file here</strong><br>or click to choose (mp3, wav, m4a, flac, ogg, txt…)`;
  dropzone.classList.toggle("has-file", !!file);
  const panes = [...form.querySelectorAll('input[name="pane"]:checked')].map((el) => el.value);
  $("target_language").required = panes.length > 0;
  $("context-field").classList.toggle("dim", !panes.includes("annotation"));
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

document.querySelectorAll(".source-tabs .tab").forEach((tab) =>
  tab.addEventListener("click", () => {
    source = tab.dataset.source;
    document.querySelectorAll(".source-tabs .tab").forEach((t) => t.classList.toggle("active", t === tab));
    document.querySelectorAll("[data-source-panel]").forEach((p) => (p.hidden = p.dataset.sourcePanel !== source));
    refresh();
  }),
);

fileInput.addEventListener("change", refresh);
form.querySelectorAll('input[name="pane"]').forEach((el) => el.addEventListener("change", refresh));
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
  if (source === "file") {
    if (!fileInput.files[0]) return showError("Choose a file first.");
    data.append("file", fileInput.files[0]);
  } else {
    if (!paste.value.trim()) return showError("Paste some text first.");
    data.append("text", paste.value);
  }
  const panes = [...form.querySelectorAll('input[name="pane"]:checked')].map((el) => el.value);
  data.append("panes", panes.join(","));
  data.append("target_language", $("target_language").value.trim());
  data.append("source_language", $("source_language").value.trim());
  data.append("context", $("context").value.trim());

  setBusy(true, "Uploading…");
  let id;
  try {
    const resp = await fetch("/api/jobs", { method: "POST", body: data });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `Upload failed (${resp.status})`);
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
  const es = new EventSource(`/api/jobs/${id}/events`);
  const go = () => { es.close(); location.href = `/view/${id}`; };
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

function fmtCost(c) {
  if (c === 0) return "$0.00";
  return c < 0.1 ? `$${c.toFixed(4)}` : `$${c.toFixed(2)}`;
}

function costLink(j) {
  if (!j.cost) return "";
  const label = fmtCost(j.cost.total) + (j.cost.simulated ? " (simulated)" : "");
  return ` · <a class="cost" href="/cost/${j.id}" target="_blank" rel="noopener" title="Cost breakdown">${label}</a>`;
}

async function loadRecent() {
  try {
    const resp = await fetch("/api/jobs");
    if (!resp.ok) return;
    const jobs = await resp.json();
    if (!jobs.length) return;
    $("recent").hidden = false;
    $("recent-list").innerHTML = jobs
      .slice(0, 10)
      .map((j) => `<li><a href="/view/${j.id}"><span class="kind ${j.kind}">${j.kind}</span>${escapeHtml(j.filename)}</a>
        <span class="meta">${j.panes.join(" · ") || "—"}${j.panes.length ? " → " + escapeHtml(j.target_language) : ""} · ${j.status} · ${new Date(j.created * 1000).toLocaleString()}${costLink(j)}</span></li>`)
      .join("");
  } catch { /* job server down: the form will report it */ }
}

refresh();
loadRecent();
