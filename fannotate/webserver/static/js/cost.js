const jobId = location.pathname.split("/").filter(Boolean).pop();
const $ = (id) => document.getElementById(id);

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function fmtCost(c) {
  if (c == null) return "—";
  if (c === 0) return "$0.00";
  return c < 0.1 ? `$${c.toFixed(4)}` : `$${c.toFixed(2)}`;
}

function fmtQty(line) {
  if (line.unit === "seconds") {
    const m = Math.floor(line.quantity / 60), s = line.quantity % 60;
    return `${line.quantity.toLocaleString()} s` + (m ? ` (${m} min ${s} s)` : "");
  }
  return `${line.quantity.toLocaleString()} ${line.unit}`;
}

function fmtRate(line) {
  return line.rate == null ? "unknown" : `$${line.rate} ${line.rate_unit.replace(/^\$ /, "")}`;
}

function render(c) {
  document.title = `Cost · ${c.filename} · Fannotate`;
  $("job-link").textContent = c.filename;
  $("job-link").href = `/view/${c.id}`;
  $("total").textContent = fmtCost(c.total) + (c.status === "running" || c.status === "queued" ? " so far" : "");
  $("simulated").hidden = !c.simulated;
  if (c.unpriced_models.length) {
    $("unpriced").hidden = false;
    $("unpriced").textContent = `No price on file for ${c.unpriced_models.join(", ")}; those lines are left out of the total.`;
  }

  const rows = [];
  for (const service of Object.keys(c.services)) {
    const lines = c.lines.filter((l) => l.service === service);
    rows.push(`<tr class="service"><td colspan="5">${escapeHtml(service)}</td></tr>`);
    let lastModel = null;
    for (const l of lines) {
      const model = l.model === lastModel ? "" : `${escapeHtml(l.model)}<br><small class="hint">${l.requests.toLocaleString()} request${l.requests === 1 ? "" : "s"}</small>`;
      lastModel = l.model;
      rows.push(`<tr><td>${model}</td><td>${escapeHtml(l.item)}</td><td class="num">${fmtQty(l)}</td>
        <td class="num">${escapeHtml(fmtRate(l))}</td><td class="num">${fmtCost(l.cost)}</td></tr>`);
    }
    rows.push(`<tr class="subtotal"><td colspan="4">${escapeHtml(service)} subtotal</td><td class="num">${fmtCost(c.services[service])}</td></tr>`);
  }
  if (!rows.length) rows.push(`<tr><td colspan="5" class="hint">No billable usage recorded for this job.</td></tr>`);
  $("lines").innerHTML = rows.join("");

  $("sources").innerHTML =
    `List prices as of ${escapeHtml(c.prices_as_of)}, before discounts and taxes. Sources: ` +
    Object.entries(c.sources).map(([name, url]) => `<a href="${escapeHtml(url)}" target="_blank" rel="noopener">${escapeHtml(name)}</a>`).join(", ") + ".";
}

async function load() {
  const resp = await fetch(`/api/jobs/${jobId}/cost`);
  if (!resp.ok) {
    $("banner").hidden = false;
    $("banner").textContent = resp.status === 404 ? "No such job." : `Could not load the cost (${resp.status}).`;
    $("total").textContent = "—";
    return;
  }
  const c = await resp.json();
  render(c);
  // Keep the total current while the job is still generating.
  if (c.status === "running" || c.status === "queued") setTimeout(load, 3000);
}

load();
