const $ = (s) => document.querySelector(s);
const fmtEUR = new Intl.NumberFormat("fr-FR", { style: "currency", currency: "EUR" });
const fmtNum = new Intl.NumberFormat("fr-FR");

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );

let state = { running: false, stats: {}, config: {}, old: {} };
let listings = [];
let deals = [];
let oldDeals = [];
let tab = "new";
let mode = "targeted";
let filterText = "";
let lastSeq = 0;
let lastDealSeq = 0;

/* ---------- mur continu : 10 cartes, 1 nouvelle / seconde ---------- */
const WALL_SIZE = 10;
let wallSlots = new Array(WALL_SIZE).fill(null);
let wallQueue = [];
let wallCursor = 0;
let wallSlotCursor = 0;

const BOGUS = new Set([
  "", "autre", "autres", "noir", "blanc", "beige", "gris", "bleu", "rouge",
  "vert", "rose", "jaune", "marron", "multicolore", "sans marque",
  "non renseignee", "non renseigné", "inconnue", "inconnu", "vintage",
  "y2k", "uniqlo", "divers",
]);

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

/* ---------- config ---------- */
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
      ? "Une catégorie précise, toutes les nouvelles annonces."
      : "Tout le catalogue — les outliers ressortent par marque.";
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
  $("#price-to").value = c.price_to ?? 60;
  $("#min-profit").value = c.min_profit ?? 8;
  $("#poll").value = c.poll_seconds ?? 5;
  $("#pages").value = c.pages ?? 1;
  $("#rpm").value = c.rpm ?? 20;
  $("#resale").value = c.resale_factor ?? 0.85;
  $("#webhook").value = c.discord_webhook || "";
  $("#scan-old").checked = !!c.scan_old;
  $("#autostart").checked = c.autostart !== false;
}

function gatherConfig() {
  const sel = $("#category");
  const custom = $("#custom-cat").value.trim();
  return {
    mode,
    catalog_id: mode === "targeted" ? (sel.value === "custom" ? custom : sel.value) : "",
    search_text: $("#search").value.trim(),
    price_from: Number($("#price-from").value) || 0,
    price_to: Number($("#price-to").value) || 60,
    min_profit: Number($("#min-profit").value) || 0,
    poll_seconds: Number($("#poll").value) || 5,
    pages: Number($("#pages").value) || 1,
    rpm: Number($("#rpm").value) || 20,
    resale_factor: Number($("#resale").value) || 0.85,
    discord_webhook: $("#webhook").value.trim(),
    scan_old: $("#scan-old").checked,
    autostart: $("#autostart").checked,
  };
}

/* ---------- state ---------- */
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
  $("#stat-scanned").textContent = fmtNum.format(s.scanned ?? 0);
  $("#stat-new").textContent = fmtNum.format(s.new_min ?? 0);
  $("#stat-deals").textContent = fmtNum.format(s.deals ?? 0);
  $("#stat-best").textContent = fmtEUR.format(s.best ?? 0);
  $("#stat-cycle").textContent =
    state.last_cycle_ms != null
      ? `${state.last_cycle_ms} ms · ${state.cycle_pages || 0}p`
      : "—";

  const err = state.last_error || "";
  const errEl = $("#last-error");
  errEl.classList.toggle("hidden", !err);
  errEl.textContent = err ? `dernière erreur : ${err}` : "";

  renderOldStatus();
}

function renderOldStatus() {
  const o = state.old || {};
  const on = state.config?.scan_old;
  const badge = $("#old-status");
  const bar = $("#old-bar");
  const section = $("#old-section");
  section.classList.toggle("hidden", tab !== "old");
  if (!badge) return;
  let text = on ? "en attente" : "désactivé";
  let cls = "";
  if (on) {
    if (!state.running) text = "à l'arrêt";
    else if (o.status === "sitemap") { text = "sitemap…"; cls = "scan"; }
    else if (o.status === "scan") { text = `scan ${o.scanned || 0}/${o.total || 0}`; cls = "scan"; }
    else if (o.status === "veille") { text = "veille"; cls = "ok"; }
    else if (o.status === "erreur") { text = "erreur scan"; cls = "err"; }
  }
  badge.textContent = text;
  badge.className = "old-status" + (cls ? " " + cls : "");
  let pct = 0;
  if (o.status === "veille") pct = 100;
  else if (o.total) pct = Math.min(100, Math.round(((o.scanned || 0) * 100) / o.total));
  bar.style.width = pct + "%";
}

/* ---------- utilitaires ---------- */
function ageLabel(sec) {
  if (sec == null) return "";
  if (sec < 60) return `${Math.max(0, Math.round(sec))} s`;
  if (sec < 3600) return `${Math.round(sec / 60)} min`;
  if (sec < 86400) return `${Math.round(sec / 3600)} h`;
  return `${Math.round(sec / 86400)} j`;
}

function timeLeft(ts) {
  if (!ts) return "";
  const sec = Math.max(0, Date.now() / 1000 - ts);
  return `il y a ${ageLabel(sec)}`;
}

function isInteresting(d) {
  if (d.interesting != null) return !!d.interesting;
  const brand = String(d.brand || "").trim().toLowerCase();
  return !!brand && !BOGUS.has(brand) && !!d.ptype && Number(d.price) >= 3;
}

function matchesFilter(d) {
  if (!filterText) return true;
  return `${d.title} ${d.brand} ${d.size} ${d.ptype || ""}`
    .toLowerCase()
    .includes(filterText.toLowerCase());
}

function valueLabel(d) {
  const n = Number(d.comp_n || 0);
  if (d.comp == null) {
    const age = Date.now() / 1000 - (d.ts || Date.now() / 1000);
    return age > 150 ? "valeur n/d" : "analyse…";
  }
  if (n >= 5) return `${fmtEUR.format(d.comp)} · ${n} ann.`;
  return `≈ ${fmtEUR.format(d.comp)} · ${n} ann.`;
}

function profitParts(d, forceFinal = false) {
  const final = forceFinal || (!!d.scored && Number(d.comp_n || 0) >= 5 && d.profit != null);
  if (!final) {
    if (d.profit != null && Number(d.comp_n || 0) > 0) {
      return {
        text: `≈ ${d.profit >= 0 ? "+" : ""}${fmtEUR.format(d.profit)}`,
        cls: "estimate",
        label: "estimation",
      };
    }
    return { text: "—", cls: "pending", label: "en attente" };
  }
  const cls = d.profit < 0 ? "neg" : (d.deal ? "good" : "");
  return {
    text: `${d.profit >= 0 ? "+" : ""}${fmtEUR.format(d.profit)}`,
    cls,
    label: d.deal ? "bon deal" : "profit est.",
  };
}

function dealRowHTML(d, opts = {}) {
  const ageSec = opts.age ?? (Date.now() / 1000 - (d.ts || Date.now() / 1000));
  const meta = [d.brand, d.ptype, d.size, d.status].filter(Boolean);
  const final = opts.final ?? !!d.scored;
  const dealClass = (d.deal || (final && d.profit >= (state.config?.min_profit ?? 8))) ? " is-deal" : "";
  const p = profitParts(d, !!opts.final || !!d.deal);
  const tag = opts.old
    ? `<span class="tag age">${d.age_h ? Math.round(d.age_h) + " h" : "24 h +"}</span>`
    : opts.tag
      ? `<span class="tag ${opts.tagClass || "live"}">${opts.tag}</span>`
      : `<span class="tag live">NOUVEAU</span>`;
  return `
    <article class="deal${dealClass}${opts.old ? " old" : ""}" data-seq="${d.seq}">
      <a class="thumb" href="${esc(d.url)}" target="_blank" rel="noopener">
        ${d.photo ? `<img src="${esc(d.photo)}" alt="" loading="lazy" referrerpolicy="no-referrer">` : `<span class="thumb-empty">V</span>`}
      </a>
      <div class="deal-main">
        <div class="deal-title-row">
          <a class="deal-title" href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.title)}</a>
          ${tag}
        </div>
        <div class="deal-meta">
          ${meta.map((m) => `<span>${esc(m)}</span>`).join("") || `<span>sans marque</span>`}
        </div>
        <div class="deal-prices">
          <span class="buy">${fmtEUR.format(d.price)}</span>
          <span class="median">${valueLabel(d)}</span>
          <span class="seen">${opts.old ? "" : timeLeft(d.ts)}</span>
        </div>
      </div>
      <div class="deal-profit">
        <span class="profit-value ${p.cls}">${p.text}</span>
        <span class="profit-label">${p.label}</span>
      </div>
    </article>`;
}

function emptyHTML() {
  const lines = {
    new: ["Le mur est vide.", "Lance la chasse — 10 annonces arrivent ici, puis une nouvelle par seconde."],
    deals: ["Aucun bon deal pour l'instant.", "Il faut 5 annonces similaires et une marge réelle après frais."],
    old: ["Aucune occasion ≥ 24 h.", "Active le scan ancien dans les réglages pour remplir ce rail."],
  };
  const [head, sub] = lines[tab] || lines.new;
  return `<div class="empty"><div class="empty-mark">◉</div><p>${head}</p><span>${sub}</span></div>`;
}

/* ---------- mur ---------- */
function wallSort(a, b) {
  const score = (d) => {
    let s = 0;
    if (d.deal) s += 100;
    if (d.profit != null && d.profit > 0) s += 40 + Math.min(30, d.profit);
    else if (!d.scored) s += 20;
    else if (d.profit != null && d.profit < 0) s -= 40;
    if (isInteresting(d)) s += 5;
    return s;
  };
  const diff = score(b) - score(a);
  if (diff) return diff;
  return b.seq - a.seq;
}

function wallFiltered() {
  const all = listings.filter(matchesFilter);
  const fresh = all.filter((d) => d.deal || !d.scored);
  if (fresh.length >= WALL_SIZE) return fresh.sort(wallSort);
  const winners = all.filter(
    (d) => d.deal || !d.scored || (d.profit != null && d.profit > 0 && Number(d.comp_n || 0) >= 5)
  );
  if (winners.length >= WALL_SIZE) return winners.sort(wallSort);
  // pour que le mur ne s'arrête jamais, on recycle le reste du flux
  return all.sort(wallSort);
}

function wallCardHTML(d, animate) {
  const deal = !!d.deal;
  const p = profitParts(d);
  const age = Math.max(0, Date.now() / 1000 - (d.ts || Date.now() / 1000));
  const badge = deal ? "BON DEAL" : (age < 900 ? "NOUVEAU" : "EN LIGNE");
  return `
    <article class="wall-card${deal ? " is-deal" : ""}${animate ? " enter" : ""}" data-seq="${d.seq}">
      <a class="wall-photo" href="${esc(d.url)}" target="_blank" rel="noopener">
        ${d.photo ? `<img src="${esc(d.photo)}" alt="" loading="eager" referrerpolicy="no-referrer">` : `<span class="thumb-empty">V</span>`}
        <span class="wall-badge${deal ? " is-hot" : ""}">${badge}</span>
        <span class="wall-age">${ageLabel(age)}</span>
      </a>
      <div class="wall-body">
        <div class="wall-brand-row">
          <span class="wall-brand">${esc(d.brand || "sans marque")}</span>
          ${d.size ? `<span class="wall-size">${esc(d.size)}</span>` : ""}
        </div>
        <a class="wall-title" href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.title)}</a>
        <div class="wall-price-row">
          <span class="wall-price">${fmtEUR.format(d.price)}</span>
          <span class="wall-profit ${p.cls}">${p.text}</span>
        </div>
        <div class="wall-value">${valueLabel(d)}</div>
      </div>
    </article>`;
}

function updateWallMeta() {
  const n = wallSlots.filter(Boolean).length;
  const wait = wallQueue.length ? ` · ${wallQueue.length} en attente` : "";
  $("#wall-meta").textContent = `${n} à l'écran · 1 / s${wait}`;
}

function renderWallSlot(i, animate) {
  const slot = document.querySelector(`.wall-slot[data-slot="${i}"]`);
  if (!slot) return;
  const d = wallSlots[i];
  if (!d) {
    slot.innerHTML = `<div class="wall-placeholder"><span>…</span></div>`;
    return;
  }
  slot.innerHTML = wallCardHTML(d, animate);
}

function renderWall(reset = false) {
  const el = $("#deals");
  el.className = "deals wall";
  el.classList.remove("hidden");
  if (reset || !wallSlots.some(Boolean)) {
    const ranked = wallFiltered();
    wallSlots = ranked.slice(0, WALL_SIZE);
    while (wallSlots.length < WALL_SIZE) wallSlots.push(null);
    wallQueue = [];
    wallCursor = 0;
    wallSlotCursor = 0;
  }
  if (!wallSlots.some(Boolean)) {
    el.innerHTML = emptyHTML();
    $("#feed-count").textContent = "0";
    updateWallMeta();
    return;
  }
  el.innerHTML = Array.from(
    { length: WALL_SIZE },
    (_, i) => `<div class="wall-slot" data-slot="${i}"></div>`
  ).join("");
  wallSlots.forEach((d, i) => renderWallSlot(i, false));
  $("#feed-count").textContent = fmtNum.format(wallFiltered().length);
  updateWallMeta();
}

function pickWallCandidate(visible) {
  while (wallQueue.length) {
    const cand = wallQueue.shift();
    if (cand && !visible.has(cand.id) && matchesFilter(cand)) {
      return cand;
    }
  }
  const ranked = wallFiltered();
  if (!ranked.length) return null;
  for (let attempt = 0; attempt < ranked.length; attempt++) {
    const cand = ranked[wallCursor % ranked.length];
    wallCursor++;
    if (!visible.has(cand.id)) return cand;
  }
  // moins de 10 annonces : on recycle pour que le flux ne s'arrête jamais
  return ranked[wallCursor++ % ranked.length];
}

function nextRotatingSlot() {
  for (let i = 0; i < WALL_SIZE; i++) {
    const idx = (wallSlotCursor + i) % WALL_SIZE;
    const d = wallSlots[idx];
    if (!d || !d.deal) {
      wallSlotCursor = (idx + 1) % WALL_SIZE;
      return idx;
    }
  }
  const idx = wallSlotCursor % WALL_SIZE;
  wallSlotCursor = (idx + 1) % WALL_SIZE;
  return idx;
}

function tickWall() {
  if (tab !== "new" || document.hidden || !listings.length) return;
  const visible = new Set(wallSlots.filter(Boolean).map((d) => d.id));
  const next = pickWallCandidate(visible);
  if (!next) return;
  const slot = nextRotatingSlot();
  wallSlots[slot] = next;
  renderWallSlot(slot, true);
  updateWallMeta();
}

/* ---------- listes deals / vieilles annonces ---------- */
function currentList() {
  let list;
  if (tab === "deals") list = [...deals].sort((a, b) => b.profit - a.profit);
  else if (tab === "old") list = oldDeals;
  else list = listings;
  return list.filter(matchesFilter);
}

function renderFeed() {
  if (tab === "new") {
    renderWall(false);
    return;
  }
  const el = $("#deals");
  el.className = "deals";
  if (tab === "old") {
    el.innerHTML = "";
    return;
  }
  const list = currentList();
  $("#feed-count").textContent = fmtNum.format(list.length);
  el.innerHTML = list.length
    ? list.slice(0, 250).map((d) =>
        dealRowHTML(d, { final: true, tag: "DEAL", tagClass: "live" })
      ).join("")
    : emptyHTML();
}

function renderOld() {
  const el = $("#old-deals");
  if (!oldDeals.length) {
    el.innerHTML = `<div class="empty old-empty"><div class="empty-mark">◷</div><p>Rien en rayon.</p><span>${state.config?.scan_old ? "Le scanner tourne en arrière-plan." : "Scan désactivé."}</span></div>`;
    return;
  }
  const list = [...oldDeals].sort((a, b) => b.profit - a.profit).slice(0, 20);
  el.innerHTML = list
    .map((d) => dealRowHTML(d, { old: true, final: true, age: (d.age_h || 0) * 3600 }))
    .join("");
}

/* ---------- événements ---------- */
function enqueueListing(d) {
  if (listings.some((x) => x.id === d.id)) return;
  listings.unshift(d);
  if (listings.length > 600) listings.length = 600;
  lastSeq = Math.max(lastSeq, d.seq);

  if (d.deal) {
    deals.unshift(d);
    if (deals.length > 200) deals.length = 200;
  }

  if (tab === "new" && matchesFilter(d)) {
    const empty = wallSlots.findIndex((x) => !x);
    if (empty >= 0) {
      wallSlots[empty] = d;
      renderWallSlot(empty, true);
    } else {
      wallQueue.push(d);
      if (wallQueue.length > 300) wallQueue = wallQueue.slice(-300);
    }
    updateWallMeta();
  }

  if (d.deal) {
    if (tab === "deals") renderFeed();
    toast(d);
  }
}

function enqueueDeal(d) {
  if (deals.some((x) => x.seq === d.seq)) return;
  if (d.section === "old") {
    oldDeals.push(d);
    oldDeals.sort((a, b) => b.profit - a.profit);
    if (oldDeals.length > 40) oldDeals.length = 40;
    renderOld();
    return;
  }
  deals.unshift(d);
  if (deals.length > 200) deals.length = 200;
  lastDealSeq = Math.max(lastDealSeq, d.seq);
  const li = listings.find((x) => x.id === d.id);
  if (li) {
    li.deal = true;
    li.comp = d.comp;
    li.profit = d.profit;
    li.comp_n = d.comp_n;
    li.scored = true;
    const idx = wallSlots.findIndex((x) => x && x.id === d.id);
    if (idx >= 0) renderWallSlot(idx, false);
  }
  if (tab === "deals") renderFeed();
  toast(d);
}

/* rafraîchit les scores calculés en arrière-plan (SSE ne rejoue pas les mises à jour) */
let syncing = false;
async function syncScores() {
  if (!state.running || syncing) return;
  syncing = true;
  try {
    const [ls, ds] = await Promise.all([
      api("/api/listings?limit=500"),
      api("/api/deals?section=live&limit=200"),
    ]);
    const changed = new Set();
    const byId = new Map(listings.map((d) => [d.id, d]));
    for (const inc of ls) {
      const cur = byId.get(inc.id);
      if (!cur) continue;
      if (cur.scored !== inc.scored || cur.comp !== inc.comp || cur.profit !== inc.profit ||
          cur.comp_n !== inc.comp_n || cur.deal !== inc.deal) {
        Object.assign(cur, inc);
        changed.add(inc.id);
      }
    }
    const known = new Set(listings.map((d) => d.id));
    const missing = ls.filter((d) => !known.has(d.id));
    if (missing.length) {
      listings = [...missing, ...listings].slice(0, 600);
      for (const d of missing) changed.add(d.id);
    }
    const knownDeals = new Set(deals.map((d) => d.seq));
    const newDeals = ds.filter((d) => !knownDeals.has(d.seq));
    if (newDeals.length) {
      deals = [...newDeals, ...deals].sort((a, b) => b.seq - a.seq).slice(0, 200);
      for (const d of newDeals) {
        const li = listings.find((x) => x.id === d.id);
        if (li) {
          li.deal = true;
          li.comp = d.comp;
          li.profit = d.profit;
          li.comp_n = d.comp_n;
          li.scored = true;
        }
      }
    }
    if (tab === "new") {
      for (let i = 0; i < WALL_SIZE; i++) {
        const d = wallSlots[i];
        if (d && changed.has(d.id)) renderWallSlot(i, false);
      }
      updateWallMeta();
    } else if (tab === "deals" && newDeals.length) {
      renderFeed();
    }
  } catch {}
  finally {
    syncing = false;
  }
}

function toast(d) {
  const a = document.createElement("a");
  a.className = "toast";
  a.href = d.url;
  a.target = "_blank";
  a.rel = "noopener";
  a.innerHTML = `
    <div>
      <span class="toast-kicker">BON DEAL · ${esc(d.brand || "sans marque")}</span>
      <span class="toast-title">${esc(d.title)}</span>
    </div>
    <span class="toast-profit">+${fmtEUR.format(d.profit)}</span>`;
  $("#toasts").appendChild(a);
  setTimeout(() => {
    a.classList.add("out");
    setTimeout(() => a.remove(), 320);
  }, 5200);
}

/* ---------- actions ---------- */
async function startHunt() {
  const btn = $("#toggle");
  btn.disabled = true;
  try {
    state = await api("/api/start", { method: "POST", body: JSON.stringify(gatherConfig()) });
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

async function runDiag() {
  const out = $("#diag-out");
  out.classList.remove("hidden");
  out.textContent = "test de connexion…";
  try {
    const d = await api("/api/diag");
    out.textContent = JSON.stringify(d, null, 2);
  } catch (e) {
    out.textContent = `erreur : ${e.message}`;
  }
}

async function setTab(next) {
  tab = next;
  document.querySelectorAll("#tabs button").forEach((b) =>
    b.classList.toggle("active", b.dataset.tab === next)
  );
  $("#old-section").classList.toggle("hidden", next !== "old");
  $("#deals").classList.toggle("hidden", next === "old");
  if (next === "old") renderOld();
  else if (next === "new") renderWall(false);
  else renderFeed();
}

/* ---------- wire ---------- */
function wire() {
  $("#mode").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-mode]");
    if (b) setMode(b.dataset.mode);
  });

  $("#category").addEventListener("change", (e) => {
    $("#custom-cat").classList.toggle("hidden", e.target.value !== "custom");
  });

  $("#tabs").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-tab]");
    if (b) setTab(b.dataset.tab);
  });

  $("#filter").addEventListener("input", (e) => {
    filterText = e.target.value.trim();
    if (tab === "new") renderWall(true);
    else renderFeed();
  });

  $("#toggle").addEventListener("click", () => (state.running ? stopHunt() : startHunt()));
  $("#diag").addEventListener("click", runDiag);

  $("#apply").addEventListener("click", async () => {
    if (state.running) {
      await startHunt();
      $("#apply-hint").textContent = "Réglages appliqués, chasse relancée.";
    } else {
      try {
        await api("/api/start", { method: "POST", body: JSON.stringify(gatherConfig()) });
        await api("/api/stop", { method: "POST" });
        $("#apply-hint").textContent = "Réglages enregistrés. Lance la chasse.";
      } catch (e) {
        $("#apply-hint").textContent = "Erreur d'enregistrement.";
      }
    }
  });

  const es = new EventSource("/api/stream");
  es.addEventListener("listing", (e) => enqueueListing(JSON.parse(e.data)));
  es.addEventListener("deal", (e) => enqueueDeal(JSON.parse(e.data)));
  es.addEventListener("state", (e) => {
    state = JSON.parse(e.data);
    renderState();
  });

  setInterval(() => {
    if (state.running) renderState();
  }, 1000);
  setInterval(tickWall, 1000);
  setInterval(syncScores, 12000);
}

/* ---------- boot ---------- */
(async function boot() {
  wire();
  await loadCategories();
  setMode("targeted");
  try {
    const [s, ls, ds, olds] = await Promise.all([
      api("/api/state"),
      api("/api/listings?limit=500"),
      api("/api/deals?section=live&limit=200"),
      api("/api/deals?section=old&limit=40"),
    ]);
    state = s;
    fillConfig(s.config);
    listings = ls;
    deals = ds;
    oldDeals = olds;
    if (ls.length) lastSeq = Math.max(...ls.map((d) => d.seq));
    if (ds.length) lastDealSeq = Math.max(...ds.map((d) => d.seq));
    renderState();
    renderWall(true);
    renderOld();
  } catch (e) {
    console.error(e);
    renderWall(true);
  }
})();
