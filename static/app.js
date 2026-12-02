const $ = (s) => document.querySelector(s);
const fmtEUR = new Intl.NumberFormat("fr-FR", { style: "currency", currency: "EUR" });

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );

let state = { running: false, stats: { scanned: 0, deals: 0, best: 0 }, config: {} };
let deals = [];
let oldDeals = [];
let oldFlash = 0;
let filter = "all";
let mode = "targeted";
let lastSeq = 0;
const REVEAL_MS = 1000;   // un item révélé par seconde, jamais de rafale

async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

/* ---------- config UI ---------- */
async function loadCategories() {
  const cats = await api("/api/categories");
  const sel = $("#category");
  sel.innerHTML =
    cats.map((c) => `<option value="${esc(c.id)}">${esc(c.label)}</option>`).join("") +
    `<option value="custom">Personnalisé…</option>`;
  sel.value = "1904";
}

function setMode(m) {
  mode = m;
  document.querySelectorAll("#mode button").forEach((b) =>
    b.classList.toggle("active", b.dataset.mode === m)
  );
  $("#cat-field").classList.toggle("hidden", m === "global");
  $("#mode-hint").textContent =
    m === "targeted"
      ? "Surveille une catégorie précise."
      : "Scanne tout le catalogue — détecte les outliers par marque.";
}

function fillConfig(c) {
  if (!c) return;
  setMode(c.mode === "global" ? "global" : "targeted");
  const sel = $("#category");
  const cat = String(c.catalog_id || "");
  if (cat && [...sel.options].some((o) => o.value === cat)) {
    sel.value = cat;
  } else if (cat) {
    sel.value = "custom";
    $("#custom-cat").value = cat;
    $("#custom-cat").classList.remove("hidden");
  }
  $("#search").value = c.search_text || "";
  $("#price-from").value = c.price_from ?? 0;
  $("#price-to").value = c.price_to ?? 0;
  $("#min-profit").value = c.min_profit ?? 8;
  $("#poll").value = c.poll_seconds ?? 5;
  $("#webhook").value = c.discord_webhook || "";
}

function gatherConfig() {
  const sel = $("#category");
  const custom = $("#custom-cat").value.trim();
  return {
    mode,
    catalog_id:
      mode === "targeted" ? (sel.value === "custom" ? custom : sel.value) : "",
    search_text: $("#search").value.trim(),
    price_from: Number($("#price-from").value) || 0,
    price_to: Number($("#price-to").value) || 40,
    min_profit: Number($("#min-profit").value) || 8,
    poll_seconds: Number($("#poll").value) || 5,
    discord_webhook: $("#webhook").value.trim(),
  };
}

/* ---------- state rendering ---------- */
function renderState() {
  const running = !!state.running;
  const cd = state.cooldown || 0;
  const pill = $("#status-pill");
  pill.classList.toggle("live", running);
  pill.classList.toggle("cool", running && cd > 0);
  $("#status-label").textContent = running
    ? cd > 0
      ? `pause Vinted · ${Math.ceil(cd)}s`
      : "en chasse"
    : "à l'arrêt";

  const btn = $("#toggle");
  btn.textContent = running ? "Arrêter" : "Lancer la chasse";
  btn.classList.toggle("stop", running);

  const s = state.stats || {};
  $("#stat-scanned").textContent = s.scanned ?? 0;
  $("#stat-deals").textContent = s.deals ?? 0;
  $("#stat-best").textContent = fmtEUR.format(s.best ?? 0);

  const err = state.last_error || "";
  const errEl = $("#last-error");
  errEl.classList.toggle("hidden", !err);
  errEl.textContent = err ? `dernière erreur : ${err}` : "";

  renderUptime();
  renderOldStatus();
}

function renderUptime() {
  const el = $("#stat-uptime");
  if (!state.running || !state.started_at) {
    el.textContent = "—";
    return;
  }
  const secs = Math.max(0, Math.floor(Date.now() / 1000 - state.started_at));
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  el.textContent =
    h > 0
      ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`
      : `${m}:${String(s).padStart(2, "0")}`;
}

/* ---------- deals ---------- */
function emptyHTML() {
  return `
    <div class="empty">
      <div class="empty-mark">◉</div>
      <p>Le rail est vide.</p>
      <span>Lance la chasse — les pépites arrivent ici.</span>
    </div>`;
}

function ageLabel(h) {
  if (!h) return "≥ 24 h";
  if (h < 48) return `≈ ${Math.round(h)} h`;
  return `≈ ${Math.round(h / 24)} j`;
}

function dealHTML(d, old = false) {
  const meta = [d.brand, d.size, d.status].filter(Boolean);
  const tags =
    `<span class="tag ${d.mode}">${d.mode === "global" ? "GLOBAL" : "CIBLÉ"}</span>` +
    (old ? `<span class="tag age">${ageLabel(d.age_h)}</span>` : "");
  return `
    <article class="deal${old ? " old" : ""}" data-seq="${d.seq}">
      <a class="thumb" href="${esc(d.url)}" target="_blank" rel="noopener">
        ${d.photo ? `<img src="${esc(d.photo)}" alt="" loading="lazy">` : ""}
      </a>
      <div class="deal-main">
        <div class="deal-title-row">
          <a class="deal-title" href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.title)}</a>
          ${tags}
        </div>
        <div class="deal-meta">
          ${meta.map((m) => `<span>${esc(m)}</span>`).join("")}
        </div>
        <div class="deal-prices">
          <span class="buy">${fmtEUR.format(d.price)}</span>
          <span class="median">médiane ${fmtEUR.format(d.comp)}</span>
        </div>
      </div>
      <div class="deal-profit">
        <span class="profit-value">+${fmtEUR.format(d.profit)}</span>
        <span class="profit-label">profit est.</span>
      </div>
    </article>`;
}

function renderDeals() {
  const list = filter === "all" ? deals : deals.filter((d) => d.mode === filter);
  const el = $("#deals");
  el.innerHTML = list.length ? list.map((d) => dealHTML(d)).join("") : emptyHTML();
}

/* ---------- occasions >= 24 h ---------- */
function oldEmptyHTML() {
  const o = state.old || {};
  let line = "Le scanner remonte les annonces de plus de 24 h en arrière-plan.";
  if (!state.running) line = "Lance la chasse pour activer le scan des annonces anciennes.";
  else if (o.status === "sitemap") line = "Chargement du sitemap Vinted…";
  else if (o.status === "scan" && o.total)
    line = `Analyse ${o.scanned || 0} / ${o.total} annonces anciennes…`;
  else if (o.status === "erreur") line = "Scan en erreur — nouvelle tentative automatique.";
  else if (o.status === "veille") line = "Passe terminée — les meilleures occasions restent affichées.";
  return `
    <div class="empty old-empty">
      <div class="empty-mark">◷</div>
      <p>Aucune occasion ≥ 24 h pour l'instant.</p>
      <span>${esc(line)}</span>
    </div>`;
}

function renderOld() {
  const el = $("#old-deals");
  if (!oldDeals.length) {
    el.innerHTML = oldEmptyHTML();
    return;
  }
  const list = [...oldDeals].sort((a, b) => b.profit - a.profit).slice(0, 10);
  el.innerHTML = list.map((d) => dealHTML(d, true)).join("");
  if (oldFlash) {
    const node = el.querySelector(`[data-seq="${oldFlash}"]`);
    if (node) node.classList.add("fresh");
  }
}

function renderOldStatus() {
  const o = state.old || {};
  const badge = $("#old-status");
  const bar = $("#old-bar");
  if (!badge || !bar) return;
  let text = "en attente";
  let cls = "";
  if (!state.running) text = "à l'arrêt";
  else if (o.status === "sitemap") { text = "sitemap…"; cls = "scan"; }
  else if (o.status === "scan") { text = `scan ${o.scanned || 0}/${o.total || 0}`; cls = "scan"; }
  else if (o.status === "veille") { text = "veille"; cls = "ok"; }
  else if (o.status === "erreur") { text = "erreur scan"; cls = "err"; }
  badge.textContent = text;
  badge.className = "old-status" + (cls ? " " + cls : "");
  let pct = 0;
  if (o.status === "veille") pct = 100;
  else if (o.total) pct = Math.min(100, Math.round(((o.scanned || 0) * 100) / o.total));
  bar.style.width = pct + "%";
  if (!oldDeals.length) renderOld();
}

/* flux lissé : l'historique se déroule à 1 item/s, les deals live passent devant */
const liveQ = [];
const histQ = [];
const known = new Set();

function enqueueLive(d) {
  if (known.has(d.seq)) return;
  known.add(d.seq);
  if (d.section === "old") {
    oldDeals.push(d);
    oldDeals.sort((a, b) => b.profit - a.profit);
    if (oldDeals.length > 40) oldDeals.length = 40;
    oldFlash = d.seq;
    renderOld();
    return;
  }
  liveQ.push(d);
}

function enqueueHistory(list) {
  for (const d of list) {
    if (known.has(d.seq)) continue;
    known.add(d.seq);
    if (d.section === "old") {
      oldDeals.push(d);
    } else {
      histQ.push(d);
    }
  }
  oldDeals.sort((a, b) => b.profit - a.profit);
  if (oldDeals.length > 40) oldDeals.length = 40;
}

function reveal(d, live) {
  if (live) deals.unshift(d);
  else deals.push(d);
  if (deals.length > 200) deals.pop();
  if (filter === "all" || filter === d.mode) {
    const el = $("#deals");
    const empty = el.querySelector(".empty");
    if (empty) empty.remove();
    el.insertAdjacentHTML(live ? "afterbegin" : "beforeend", dealHTML(d));
  }
  if (live) toast(d);
}

function revealNext() {
  if (liveQ.length) reveal(liveQ.shift(), true);
  else if (histQ.length) reveal(histQ.shift(), false);
}

function toast(d) {
  const a = document.createElement("a");
  a.className = "toast";
  a.href = d.url;
  a.target = "_blank";
  a.rel = "noopener";
  a.innerHTML = `
    <span class="toast-title">${esc(d.title)}</span>
    <span class="toast-profit">+${fmtEUR.format(d.profit)}</span>`;
  $("#toasts").appendChild(a);
  setTimeout(() => {
    a.classList.add("out");
    setTimeout(() => a.remove(), 320);
  }, 4200);
}

/* ---------- actions ---------- */
async function startHunt() {
  const btn = $("#toggle");
  btn.disabled = true;
  try {
    state = await api("/api/start", {
      method: "POST",
      body: JSON.stringify(gatherConfig()),
    });
    fillConfig(state.config);
    renderState();
  } catch (e) {
    console.error(e);
  } finally {
    btn.disabled = false;
  }
}

async function stopHunt() {
  const btn = $("#toggle");
  btn.disabled = true;
  try {
    state = await api("/api/stop", { method: "POST" });
    renderState();
  } catch (e) {
    console.error(e);
  } finally {
    btn.disabled = false;
  }
}

/* ---------- events ---------- */
function wire() {
  $("#mode").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-mode]");
    if (b) setMode(b.dataset.mode);
  });

  $("#category").addEventListener("change", (e) => {
    $("#custom-cat").classList.toggle("hidden", e.target.value !== "custom");
  });

  $("#tabs").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-filter]");
    if (!b) return;
    filter = b.dataset.filter;
    document.querySelectorAll("#tabs button").forEach((x) =>
      x.classList.toggle("active", x === b)
    );
    renderDeals();
  });

  $("#toggle").addEventListener("click", () =>
    state.running ? stopHunt() : startHunt()
  );

  $("#apply").addEventListener("click", () => {
    if (state.running) startHunt();
    else $("#apply-hint").textContent = "Réglages enregistrés. Lance la chasse.";
  });

  const es = new EventSource("/api/stream");

  es.addEventListener("deal", (e) => {
    const d = JSON.parse(e.data);
    lastSeq = Math.max(lastSeq, d.seq);
    enqueueLive(d);
  });

  es.addEventListener("state", (e) => {
    state = JSON.parse(e.data);
    renderState();
  });

  setInterval(renderUptime, 1000);
  setInterval(revealNext, REVEAL_MS);
}

/* ---------- boot ---------- */
(async function boot() {
  wire();
  await loadCategories();
  setMode("targeted");
  try {
    const [s, ds, olds] = await Promise.all([
      api("/api/state"),
      api("/api/deals?section=live&limit=30"),
      api("/api/deals?section=old&limit=40"),
    ]);
    state = s;
    fillConfig(s.config);
    enqueueHistory(olds);
    enqueueHistory(ds);   // du plus récent au plus ancien, révélés un par un
    const all = [...ds, ...olds];
    if (all.length) lastSeq = Math.max(...all.map((d) => d.seq));
    renderState();
    renderDeals();
    renderOld();
    revealNext();         // le premier tout de suite, le reste à 1/s
  } catch (e) {
    console.error(e);
    renderDeals();
    renderOld();
  }
})();
