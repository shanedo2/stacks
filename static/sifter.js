// Stacks: everyone's cards from the sorter, over /api/sifter/*. Filters run server-side; pages of 60.
// One grid, three groupings: Cards (one tile per card name, printings inside), Printings (one per printing + finish)
// and Every scan (one per physical scan, for checking what the sorter read). People are the navigation.
const $ = (id) => document.getElementById(id);
const h = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const FILTERS = ["setName", "rarity", "printing", "min_price", "max_price", "bin", "confidence", "kind", "flag"];
const FACET_LABEL = { setName: "Any set", rarity: "Any rarity", printing: "Any finish", bin: "Any bin", confidence: "Any" };
const FILTER_NAME = { setName: "Set", rarity: "Rarity", printing: "Finish", min_price: "From $", max_price: "Up to $", bin: "Bin", confidence: "Confidence", kind: "", flag: "Scryfall check", batch: "Batch" };
const SORTS = {
  card: [["name", "Name"], ["qty", "Most copies"], ["value", "Total value"], ["price", "Dearest copy"], ["gain", "Gained most since scanned"], ["recent", "Newest scan"]],
  stack: [["name", "Name"], ["set", "By set"], ["qty", "Most copies"], ["price", "Price"], ["value", "Stack value"], ["gain", "Gained most since scanned"], ["recent", "Newest scan"]],
  scan: [["seq", "Scan order"], ["price", "Price"], ["name", "Name"]],
};
const PAGE = 60, MAX_FAN = 5;
const SLEEVES = ["#e0b23c", "#4fb3a6", "#d9634c", "#8c7be0", "#6fae4f", "#e088b5", "#5b9bd8", "#b9b9a8"];
const pref = (k, ok, d) => { try { const v = localStorage.getItem("sifter." + k); return ok.includes(v) ? v : d; } catch { return d; } };
const save = (k, v) => { try { localStorage.setItem("sifter." + k, v); } catch { /* private window */ } };
let group = pref("group", ["card", "stack", "scan"], "card"), layout = pref("layout", ["grid", "list"], "grid"), art = pref("art", ["scan", "clean"], "scan");
let view = pref("view", ["cards", "value"], "cards"), range = pref("range", ["7", "30", "90", "365", "all", "scan"], "30"), val = null, vseq = 0;
let owner = "", items = [], total = 0, loading = 0, people = [], names = [], sets = null, me = { name: null, admin: true, canAdd: true };
let dead = false; // set when the page has been replaced by the "not on the guest list" screen
let drawSeq = 0; // every drawer request takes a number; a reply that is no longer the newest is dropped
let trail = []; // what the detail drawer is showing: [{t:"item",i} | {t:"stack",key,title} | {t:"scan",list,j}]

function toast(msg, ms = 4000) {
  const el = $("toast"); el.textContent = msg; el.hidden = false;
  clearTimeout(toast.t); toast.t = setTimeout(() => { el.hidden = true; }, ms);
}
const money = (v) => (v == null ? "" : "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
const count = (n) => Number(n).toLocaleString("en-US");
const plural = (n, w) => `${count(n)} ${w}${n === 1 ? "" : "s"}`;
const isFoil = (c) => !!c.printing && !/^normal$/i.test(c.printing);
const sleeve = (name) => SLEEVES[Math.max(0, names.indexOf(name)) % SLEEVES.length];
const byName = (a, b) => a.localeCompare(b);
async function api(path, opt) {
  const r = await fetch(path, opt);
  if (!r.ok) { let m = r.statusText; try { m = (await r.json()).detail || m; } catch { /* not json */ } throw Object.assign(new Error(m), { status: r.status }); }
  return r.json();
}

function params(offset) {
  const p = new URLSearchParams();
  if (owner) p.set("owner", owner);
  if ($("q").value.trim()) p.set("q", $("q").value.trim());
  if ($("batch").value) p.set("batch", $("batch").value);
  for (const f of FILTERS) { const v = $(f).value; if (v && !(f === "kind" && v === "all")) p.set(f, v); }
  if (group !== "scan") {
    if (group === "card") p.set("group", "card");
    if ($("shared").checked) p.set("shared", "1");
    if (owner && $("lack").value) p.set("lack", $("lack").value);
  }
  p.set("sort", $("sort").value);
  if (offset != null) { p.set("offset", offset); p.set("limit", PAGE); }
  return p;
}

function fillFacet(id, values) {
  const el = $(id), cur = el.value;
  el.innerHTML = `<option value="">${FACET_LABEL[id]}</option>` + values.map((v) => `<option value="${h(v)}">${h(v)}</option>`).join("");
  el.value = values.includes(cur) ? cur : "";
}
function fillSorts() {
  const list = SORTS[group], el = $("sort"), cur = el.value;
  el.innerHTML = list.map(([v, t]) => `<option value="${v}">Sort: ${t}</option>`).join("");
  el.value = list.some(([v]) => v === cur) ? cur : list[0][0];
}
function seg(k, v) { for (const b of document.querySelectorAll(`.seg[data-k="${k}"] button`)) b.classList.toggle("on", b.dataset.v === v); }
function showSegs() { for (const el of document.querySelectorAll('.seg[data-k="layout"]')) el.classList.toggle("off", group === "scan"); }

function renderPeople() {
  for (const p of people) if (!names.includes(p.owner)) names.push(p.owner);
  const all = people.reduce((a, p) => ({ cards: a.cards + p.cards, value: a.value + p.value }), { cards: 0, value: 0 });
  const row = (n, label, cards, sub, c) => `<button class="person${owner === n ? " on" : ""}" data-o="${h(n)}" style="--c:${c}"><span class="sleeve"></span><span class="nm">${h(label)}</span><span class="n">${count(cards)}</span><span class="sub">${sub}</span></button>`;
  $("people").innerHTML = row("", "Everyone", all.cards, money(all.value), "var(--dim)") +
    people.map((p) => row(p.owner, p.owner === me.name ? p.owner + " (you)" : p.owner, p.cards, `${money(p.value)} · ${plural(p.stacks, group === "card" ? "card" : "printing")}`, sleeve(p.owner))).join("");
  const many = people.length > 1;
  $("compare").hidden = !many || group === "scan";
  $("lackrow").hidden = !owner;
  const others = people.map((p) => p.owner).filter((n) => n !== owner), cur = $("lack").value;
  $("lack").innerHTML = `<option value="">nobody</option>` + others.map((n) => `<option value="${h(n)}">${h(n)}</option>`).join("");
  $("lack").value = others.includes(cur) ? cur : "";
}

async function loadBatches(keep) {
  const bs = await api("/api/sifter/batches");
  const cur = keep ? $("batch").value : "";
  const many = new Set(bs.map((b) => b.owner)).size > 1;
  $("batch").innerHTML = `<option value="">All ${bs.length} batches</option>` +
    bs.map((b) => `<option value="${h(b.batchId)}">${h(b.batchId)} ${h(b.name || "")} (${b.matched + b.unidentified})${many ? ", " + h(b.owner) : ""}</option>`).join("");
  $("batch").value = bs.some((b) => b.batchId === cur) ? cur : "";
}

async function load(append) {
  const my = ++loading;
  try {
    const r = await api((group === "scan" ? "/api/sifter/cards?" : "/api/sifter/stacks?") + params(append ? items.length : 0));
    if (my !== loading) return;
    items = append ? items.concat(r.items) : r.items; total = r.total; sets = r.sets || null;
    if (!append) {
      for (const f of Object.keys(FACET_LABEL)) fillFacet(f, r.facets[f]);
      if (r.people) people = r.people;
      else for (const n of r.facets.owner || []) if (!names.includes(n)) names.push(n);
      renderPeople(); closeDetail();
    }
    $("status").textContent = { building: "Building the Scryfall index…", missing: "No Scryfall data here, so no clean pictures.", error: "The Scryfall index failed to build." }[r.index] || "";
    const whose = owner ? (owner === me.name ? "You have" : `${h(owner)} has`) : "Between us:";
    $("summary").innerHTML = group === "scan" ? `<b>${count(total)}</b> scans`
      : `${whose} <b>${count(r.cards)}</b> cards, <b>${count(total)}</b> ${group === "card" ? "different" : "printings"}` + (r.value ? `, worth <b class="money">${money(r.value)}</b>` : "") +
        (r.flagged ? ` <span class="muted">· ${count(r.flagged)} to double-check</span>` : "");
    $("csv").href = "/api/sifter/export.csv?" + params(null);
    renderActive(); render();
    clearTimeout(load.poll);
    if (r.index === "building") load.poll = setTimeout(watchIndex, 3000);
  } catch (e) { toast("Could not load the cards: " + e.message); }
}

// While the Scryfall index builds: reload when nothing would be lost; otherwise only keep the status line honest.
async function watchIndex() {
  if ($("detail").hidden && items.length <= PAGE) return load(false);
  const my = loading, r = await api("/api/sifter/stacks?limit=1").catch(() => null);
  if (my !== loading) return; // a newer load has its own watcher
  if (r && r.index !== "building") { $("status").textContent = "Clean pictures are ready. They show on your next search or filter."; return; }
  load.poll = setTimeout(watchIndex, 3000);
}

function renderActive() {
  const chips = [];
  const txt = (f) => { const el = $(f); return el.tagName === "SELECT" ? el.selectedOptions[0].textContent : el.value; };
  for (const f of [...FILTERS, "batch"]) {
    const v = $(f).value; if (!v || (f === "kind" && v === "all")) continue;
    chips.push(`<button class="chip" data-f="${f}">${FILTER_NAME[f] ? h(FILTER_NAME[f]) + ": " : ""}${h(txt(f))} <span class="x">✕</span></button>`);
  }
  if (group !== "scan" && $("shared").checked) chips.push(`<button class="chip" data-f="shared">Two or more of us <span class="x">✕</span></button>`);
  if (group !== "scan" && owner && $("lack").value) chips.push(`<button class="chip" data-f="lack">${h($("lack").value)} doesn't have <span class="x">✕</span></button>`);
  $("active").innerHTML = chips.join("");
  $("filterbtn").textContent = chips.length ? `Filters (${chips.length})` : "Filters";
  $("filterbtn").classList.toggle("on", chips.length > 0);
}

// Fanned edges behind a tile: one per extra copy, in its owner's sleeve colour, biggest holder nearest the front.
function fan(owners, qty) {
  const small = matchMedia("(max-width:820px)").matches, step = small ? 3 : 4;
  const extra = Math.min(small ? 4 : MAX_FAN, qty - 1);
  if (extra <= 0) return "";
  const left = Object.entries(owners).sort((a, b) => b[1] - a[1] || byName(a[0], b[0])).map(([n, c]) => [n, c]);
  const cols = [];
  for (let k = 0; cols.length < extra && k < 64; k++) { const o = left[k % left.length]; if (o[1] > 0) { o[1]--; cols.push(sleeve(o[0])); } }
  const sh = cols.flatMap((c, k) => [`${step * k + 1}px ${-(step * k + 1)}px 0 0 var(--felt)`, `${step * k + step}px ${-(step * k + step)}px 0 0 ${c}`]);
  return `box-shadow:${sh.join(",")}`;
}
const scanSrc = (c) => (c ? `/api/sifter/img/${h(c.batchId)}/${h(c.batchItemId)}.jpg` : "");
const okUrl = (u) => (/^https:\/\//i.test(String(u || "")) ? u : "");
// Scryfall serves each picture in several sizes at the same address; "large" is the one whose text can be read.
const bigUrl = (u) => (/^https:\/\/cards\.scryfall\.io\/(small|normal)\//.test(u || "") ? u.replace(/\/(small|normal)\//, "/large/") : "");
function picture(cover, clean, alt) {
  const a = scanSrc(cover), b = okUrl(clean), src = art === "clean" ? b || a : a || b;
  return src ? `<span class="im${src === a ? " scan" : ""}"><img loading="lazy" decoding="async" referrerpolicy="no-referrer" src="${h(src)}" alt="${h(alt || "")}" data-s="${h(a)}" data-z="${h(bigUrl(b))}"></span>` : '<div class="noimg">no picture</div>';
}
const whoLine = (owners) => Object.keys(owners).sort(byName).map((n) => `<span><i style="--c:${sleeve(n)}"></i>${h(n)} ${owners[n]}</span>`).join("");
const flagNote = (c) => (c.kind === "unidentified" ? '<span class="flagd">Unidentified</span>' : c.flags && c.flags.some((f) => f !== "no_scryfall") ? '<span class="flagd" title="The sorter and Scryfall disagree">Check</span>' : "");
const pip = (r) => (r ? `<i class="pip ${h(String(r).toLowerCase().split(" ")[0])}" title="${h(r)}"></i>` : "");

function tile(s, i) {
  const multi = people.length > 1 || !!owner;
  const sub = group === "card" && s.nprint > 1 ? `${s.nprint} printings` : `${h(s.setAbbreviation || s.setName || "")}${s.cardNumber ? " #" + h(s.cardNumber) : ""}`;
  const price = s.price == null ? "" : group === "card" && s.low != null && s.low !== s.price ? `<span title="${money(s.low)} to ${money(s.price)}">up to ${money(s.price)}</span>` : money(s.price);
  const foil = group === "card" ? s.nprint === 1 && isFoil(s) : isFoil(s);
  const was = group === "scan" ? s.scanPrice : group === "card" && s.nprint > 1 ? s.valueWas : s.was, nowv = group === "card" && s.nprint > 1 ? s.value : s.price;
  const mv = was != null && nowv != null && Math.abs(nowv - was) >= Math.max(0.25, was * 0.05) ? `<i class="mv ${nowv > was ? "up" : "down"}" title="${money(was)} when scanned">${nowv > was ? "▲" : "▼"}</i>` : "";
  return `<button class="tile${foil ? " foil" : ""}" data-i="${i}"><div class="pic" style="${group === "scan" ? "" : fan(s.owners, s.qty)}">${picture(group === "scan" ? (s.hasImage ? s : null) : s.cover, s.scryfall && s.scryfall.image_small, s.name)}
    ${flagNote(s)}${foil ? '<span class="tag">Foil</span>' : ""}${group !== "scan" || s.qty > 1 ? `<span class="qty">${s.qty}</span>` : ""}</div>
    <div class="meta"><div class="name">${h(s.name || "Unidentified scan")}</div>
    <div class="line">${pip(s.rarity)}<span class="set">${sub}</span><span class="price">${mv}${price}</span></div>
    ${group === "scan" ? `<div class="who"><span><i style="--c:${sleeve(s.owner)}"></i>${h(s.owner)}</span></div>` : multi ? `<div class="who">${whoLine(s.owners)}</div>` : ""}</div></button>`;
}

function render() {
  const none = `<div class="empty"><h2>${total === 0 && !$("active").innerHTML && !$("q").value ? "No cards here yet" : "Nothing matches"}</h2>${total === 0 && !$("active").innerHTML && !$("q").value ? "Run a batch through the sorter, export it, then choose Add cards." : "Try a shorter search, or clear a filter."}</div>`;
  const list = layout === "list" && group !== "scan";
  $("grid").hidden = list; $("tablewrap").hidden = !list;
  if (!list) {
    let out = "", last = null;
    items.forEach((s, i) => {
      if (sets && (s.setName || "") !== last) { last = s.setName || ""; const g = sets[last] || {}; out += `<div class="sect">${h(last || "No set")}<small>${plural(g.cards || 0, "card")} · ${plural(g.stacks || 0, "printing")}${g.value ? " · " + money(g.value) : ""}</small></div>`; }
      out += tile(s, i);
    });
    $("grid").innerHTML = out || none;
  } else {
    const cols = owner ? [] : people.map((p) => p.owner);
    $("tablewrap").innerHTML = items.length ? `<table><thead><tr><th>Card</th><th class="wide">Set</th><th class="wide">Finish</th><th class="n">Price</th>${cols.map((n) => `<th class="n"><span style="color:${sleeve(n)}">■</span> ${h(n)}</th>`).join("")}<th class="n">Copies</th><th class="n wide">Value</th></tr></thead><tbody>` +
      items.map((s, i) => { const setTxt = group === "card" && s.nprint > 1 ? `${s.nprint} printings` : `${h(s.setName || "")}${s.cardNumber ? " #" + h(s.cardNumber) : ""}`; const fin = group === "card" && s.nprint > 1 ? "" : h(s.printing || "");
        return `<tr class="r" data-i="${i}"><td class="nm">${h(s.name || "Unidentified scan")}<span class="sub">${setTxt}${fin ? ", " + fin : ""}</span></td><td class="wide">${setTxt}</td><td class="wide">${fin}</td><td class="n">${money(s.price)}</td>${cols.map((n) => `<td class="n">${s.owners[n] || ""}</td>`).join("")}<td class="n"><b>${s.qty}</b></td><td class="n wide">${money(s.value)}</td></tr>`; }).join("") + "</tbody></table>"
      : none;
  }
  $("more").hidden = items.length >= total;
  $("more").textContent = `Show more (${count(total - items.length)} left)`;
}

// ---- detail drawer ----
function closeDetail() { drawSeq++; trail = []; $("detail").hidden = true; $("detail").innerHTML = ""; document.body.classList.remove("open"); for (const t of document.querySelectorAll(".tile.on")) t.classList.remove("on"); }
function draw(html) {
  const back = trail.length > 1, top = trail[0];
  $("detail").innerHTML = `<div class="dtop">${back ? '<button id="dback">Back</button>' : ""}<span class="sp"></span>${!back && top.i != null ? '<button id="dprev" aria-label="Previous card">‹</button><button id="dnext" aria-label="Next card">›</button>' : ""}<button id="dclose">Close</button></div>` + html;
  $("detail").hidden = false; $("detail").scrollTop = 0; document.body.classList.add("open");
  for (const t of document.querySelectorAll(".tile.on")) t.classList.remove("on");
  const el = document.querySelector(`.tile[data-i="${top.i}"]`); if (el) el.classList.add("on");
}
const shareBlock = (owners, price) => { const ns = Object.keys(owners).sort((a, b) => owners[b] - owners[a] || byName(a, b)); const sum = ns.reduce((a, n) => a + owners[n], 0);
  return `<div class="share"><div class="bar">${ns.map((n) => `<i style="--c:${sleeve(n)};flex:${owners[n]}"></i>`).join("")}</div><div class="rows">${ns.map((n) => `<i style="--c:${sleeve(n)}"></i><span>${h(n)}</span><b>${owners[n]}</b><span class="muted">${price != null ? money(price * owners[n]) : ""}</span>`).join("")}</div></div>` + (sum ? "" : ""); };

function openItem(i) {
  const s = items[i]; if (!s) return;
  trail = [{ t: "item", i }]; showStack.again = null;
  if (group === "scan") return showScan([s], 0);
  if (group === "card" && s.nprint > 1) return showCard(s);
  showStack(group === "card" ? s.printings[0].stack : s.stack, s);
}
function showCard(s) {
  drawSeq++;
  draw(`<div class="dhead">${picture(s.cover, s.scryfall && s.scryfall.image_small, s.name)}<div><h2>${h(s.name)}</h2><div class="muted">${s.nprint} printings</div>
    <div class="big">${s.qty} <span class="muted">${s.qty === 1 ? "copy" : "copies"}</span></div><div class="big money" style="font-size:22px">${money(s.value)}</div></div></div>
    ${shareBlock(s.owners, null)}<h3>Printings</h3>` +
    s.printings.map((p, j) => `<button class="prow" data-j="${j}">${picture(p.cover, p.image_small, "")}<span class="t"><b>${h(p.setName || "")}${p.cardNumber ? " #" + h(p.cardNumber) : ""}</b><span class="muted">${h(p.printing || "")}${p.price != null ? " · " + money(p.price) : ""}</span><span class="who">${whoLine(p.owners)}</span></span><span class="q">${p.qty}</span></button>`).join("") +
    (s.nprint > s.printings.length ? `<p class="muted">Showing the first ${s.printings.length}. Switch to Printings and search this name for the rest.</p>` : ""));
  $("detail").onclick = (e) => { const b = e.target.closest(".prow"); if (!b) return; const p = s.printings[+b.dataset.j]; trail.push({ t: "stack" }); showStack(p.stack, { ...p, name: s.name, scryfall: { image_small: p.image_small } }); };
}
async function showStack(key, s) {
  const p = new URLSearchParams({ key }); if (owner) p.set("owner", owner); if ($("batch").value) p.set("batch", $("batch").value);
  const my = ++drawSeq;
  const r = await api("/api/sifter/stack?" + p).catch((e) => { toast(e.message); return null; });
  if (!r || my !== drawSeq) return;
  const own = {}; for (const c of r.items) own[c.owner] = (own[c.owner] || 0) + c.qty;
  const qty = Object.values(own).reduce((a, b) => a + b, 0), c0 = r.items[0];
  const priced = r.items.filter((c) => c.price != null), worth = priced.reduce((a, c) => a + c.price * c.qty, 0);
  draw(`<div class="dhead">${picture(s.cover, s.scryfall && s.scryfall.image_small, s.name)}<div><h2>${h(s.name || c0.name || "Unidentified scan")}</h2>
    <div class="muted">${h(s.setName || "")}${s.cardNumber ? " #" + h(s.cardNumber) : ""}</div><div class="muted">${[s.printing, s.rarity, c0.condition].filter(Boolean).map(h).join(", ")}</div>
    <div class="big">${qty} <span class="muted">${qty === 1 ? "copy" : "copies"}</span></div><div class="big money" style="font-size:22px">${priced.length ? money(worth) : ""} <span class="muted">${s.price != null && qty > 1 ? money(s.price) + " each" : ""}</span></div></div></div>
    ${shareBlock(own, s.price)}<div id="askbox"></div><div id="pbox"></div><h3>${plural(r.items.length, "scan")}</h3>
    <div class="strip">` + r.items.map((c, j) => `<figure data-j="${j}">${c.hasImage ? `<img loading="lazy" src="${scanSrc(c)}" alt="scan">` : `<div class="noimg">no photo kept${c.qty > 1 ? ", " + c.qty + " copies" : ""}</div>`}<figcaption><i style="--c:${sleeve(c.owner)}"></i>${h(c.owner)}${c.qty > 1 ? " ×" + c.qty : ""}${c.bin ? ", " + h(c.bin) : ""}</figcaption></figure>`).join("") + "</div>");
  $("detail").onclick = (e) => { const f = e.target.closest(".strip figure"); if (!f) return; trail.push({ t: "scan" }); showScan(r.items, +f.dataset.j, () => { trail.pop(); showStack(key, s); }); };
  showStack.again = null;
  askBox(key, own, my);
  priceBox(key, my);
}
const SKIP = new Set(["kind", "scryfall", "flags", "hasImage", "skus", "stack", "card", "tcg", "qty", "source", "pk", "price", "priceDay"]);
async function showScan(list, j, back) {
  const c = list[j], my = ++drawSeq;
  const full = await api(`/api/sifter/cards/${c.batchId}/${c.batchItemId}`).catch((e) => { toast(e.message); return null; });
  if (!full || my !== drawSeq) return;
  const sf = full.scryfall, d = (k) => (full.flags.includes(k) ? ' class="diff"' : "");
  const cmp = sf ? `<table><tr><th></th><th>The sorter read</th><th>Scryfall says</th></tr>
    <tr${d("name")}><th>Name</th><td>${h(full.name)}</td><td>${h(sf.name)}</td></tr><tr${d("set")}><th>Set</th><td>${h(full.setName)} (${h(full.setAbbreviation)})</td><td>${h(String(sf.set_code || "").toUpperCase())}</td></tr>
    <tr${d("number")}><th>Number</th><td>${h(full.cardNumber)}</td><td>${h(sf.collector_number)}</td></tr></table>${okUrl(sf.uri) ? `<p><a href="${h(sf.uri)}" target="_blank" rel="noopener noreferrer">Open on Scryfall</a></p>` : ""}`
    : full.legacyId ? '<p class="muted">Scryfall has no card with this product number.</p>' : "";
  draw(`<h2>${h(full.name || "Unidentified scan")}</h2><p class="muted">${h(full.setName || "")}${full.cardNumber ? " #" + h(full.cardNumber) : ""}${list.length > 1 ? ` · scan ${j + 1} of ${list.length}` : ""} · ${h(full.owner)}, batch ${h(full.batchId)}</p>
    ${list.length > 1 ? `<p><button id="sprev"${j ? "" : " disabled"}>Previous scan</button> <button id="snext"${j < list.length - 1 ? "" : " disabled"}>Next scan</button></p>` : ""}
    <div class="pair"><figure>${full.hasImage ? `<img src="${scanSrc(full)}" alt="scan">` : '<div class="noimg" style="aspect-ratio:63/88">no photo kept</div>'}<figcaption>Our scan</figcaption></figure>
    ${sf && okUrl(sf.image_normal) ? `<figure><img src="${h(sf.image_normal)}" alt="Scryfall picture" referrerpolicy="no-referrer"><figcaption>Scryfall</figcaption></figure>` : ""}</div>${cmp}
    <details class="raw"><summary>Everything the sorter recorded</summary><table>${Object.entries(full).filter(([k]) => !SKIP.has(k)).map(([k, v]) => `<tr><th>${h(k)}</th><td>${h(typeof v === "object" ? JSON.stringify(v) : v)}</td></tr>`).join("")}</table></details>`);
  $("detail").onclick = null; showStack.again = back || null;
  if ($("sprev")) { $("sprev").onclick = () => showScan(list, j - 1, back); $("snext").onclick = () => showScan(list, j + 1, back); }
}
function goBack() { if (showStack.again) return showStack.again(); trail.pop(); const t = trail[0]; if (t && t.i != null) openItem(t.i); else closeDetail(); }
function step(d) { const t = trail[0]; if (!t) return; const j = t.i + d; if (j >= 0 && j < items.length) { openItem(j); const el = document.querySelector(`[data-i="${j}"]`); if (el) el.scrollIntoView({ block: "nearest" }); } }

// ---- a closer look: hover any card picture to read it; tap or click the big ones in the drawer ----
// The clean Scryfall picture is the readable one (our scans are 446 px wide); when the picture is our own scan,
// both are shown so the real card can be compared with the reference.
function lookAt(img) {
  const src = img.currentSrc || img.src || "", scan = img.dataset.s || (/\/api\/sifter\/img\//.test(src) ? src : ""), clean = img.dataset.z || bigUrl(src);
  const fig = (u, cap, cls) => (u ? `<figure><span class="im ${cls}"><img src="${h(u)}" alt="${h(img.alt || cap)}" referrerpolicy="no-referrer"></span><figcaption>${cap}</figcaption></figure>` : "");
  return { n: (scan ? 1 : 0) + (clean ? 1 : 0), html: fig(clean, "Scryfall picture", "") + fig(scan, "Our scan", "scan") };
}
let zt;
function hideZoom() { clearTimeout(zt); $("zoom").hidden = true; }
document.addEventListener("pointerover", (e) => {
  if (e.pointerType !== "mouse") return;
  const img = e.target.closest && e.target.closest("#grid img, #tablewrap img, #value img, #detail img");
  if (!img || img.closest("#zoom")) return hideZoom(); // moved onto something that is not a card picture
  clearTimeout(zt);
  zt = setTimeout(() => {
    if (!img.isConnected) return; // the page redrew while we waited
    const z = $("zoom"), box = img.getBoundingClientRect(), look = lookAt(img);
    if (!look.n || box.width > 330) return; // nothing bigger to show, or it is already big
    const vw = innerWidth, vh = innerHeight, hgt = Math.min(vh - 56, 660), one = Math.round((hgt - 26) * 63 / 88);
    const room = Math.max(box.left, vw - box.right) - 28, both = look.n === 2 && room >= one * 2 + 34;
    z.innerHTML = both ? look.html : look.html.split("</figure>")[0] + "</figure>";
    const w = (both ? one * 2 + 14 : one) + 20;
    z.style.setProperty("--zh", hgt - 26 + "px");
    z.style.left = (vw - box.right - 14 >= w || vw - box.right > box.left ? Math.max(8, Math.min(box.right + 14, vw - w - 8)) : Math.max(8, box.left - 14 - w)) + "px";
    z.style.top = Math.max(8, Math.min(box.top + box.height / 2 - hgt / 2, vh - hgt - 20)) + "px";
    z.hidden = false;
  }, 140);
});
document.addEventListener("pointerout", (e) => { if (e.target.tagName === "IMG") hideZoom(); });
addEventListener("scroll", hideZoom, true); addEventListener("pointerdown", hideZoom, true);
$("detail").addEventListener("click", (e) => {
  const img = e.target.closest(".dhead img, .pair img"); if (!img) return;
  const look = lookAt(img); if (!look.n) return;
  e.stopPropagation(); hideZoom(); $("lbbody").innerHTML = look.html; $("lb").showModal();
});
$("lb").addEventListener("click", () => $("lb").close());

// ---- adding cards ----
function askOwner(files) {
  return new Promise((resolve) => {
    const d = $("who"), cur = owner || me.name || names[0] || "";
    $("whofiles").textContent = files.length === 1 ? files[0].name : files.length + " zip files";
    $("wholist").innerHTML = names.map((n) => `<label class="chip"><input type="radio" name="who" value="${h(n)}"${n === cur ? " checked" : ""}>${h(n)}</label>`).join("");
    $("whonew").value = ""; d.returnValue = "cancel";
    d.onclose = () => { if (d.returnValue !== "ok") return resolve(null); const typed = $("whonew").value.trim().replace(/\s+/g, " "); const picked = d.querySelector("input[name=who]:checked"); resolve(typed || (picked && picked.value) || null); };
    d.showModal();
  });
}
async function addCards(files) {
  if (!me.canAdd) return toast("You can look, but adding cards is switched off for you.");
  const who = me.admin ? await askOwner(files) : me.name; // friends always add under their own name; the server decides the same
  if (!who) return;
  for (const f of files) {
    toast(`Adding ${f.name} for ${who}…`, 60000);
    try {
      const r = await api("/api/sifter/import" + (me.admin ? "?owner=" + encodeURIComponent(who) : ""), { method: "POST", body: f, headers: { "content-type": "application/zip" } });
      if (r.skipped) { toast(`Batch ${r.batchId}: ${r.warnings.join("; ")}`, 8000); continue; }
      toast(`Added batch ${r.batchId} for ${r.owner}: ${r.matched} identified, ${r.unidentified} not, ${r.images} photos` + (r.replaced ? " (replaced the earlier copy)" : "") + (r.warnings.length ? ". " + r.warnings.join("; ") : ""), 8000);
      await loadBatches(true);
    } catch (e) { toast(`${f.name} was not added: ${e.message}`, 10000); }
  }
  load(false);
}

// ---- wiring ----
let debounce; const soon = () => { clearTimeout(debounce); debounce = setTimeout(() => load(false), 250); };
$("q").addEventListener("input", soon);
for (const f of [...FILTERS, "batch"]) $(f).addEventListener("change", soon);
$("sort").onchange = () => load(false); $("shared").onchange = () => load(false); $("lack").onchange = () => load(false);
$("people").onclick = (e) => { const b = e.target.closest("[data-o]"); if (!b) return; owner = b.dataset.o; if (!owner) $("lack").value = ""; load(false); if (view === "value") loadValue(); };
document.addEventListener("click", (e) => {
  const b = e.target.closest(".seg[data-k] button"); if (!b) return;
  const k = b.parentElement.dataset.k, v = b.dataset.v;
  if (k === "group") { group = v; save(k, v); seg(k, v); showSegs(); fillSorts(); load(false); }
  if (k === "layout") { layout = v; save(k, v); seg(k, v); closeDetail(); render(); }
  if (k === "art") { art = v; save(k, v); seg(k, v); render(); }
  if (k === "view") { view = v; save(k, v); setView(); }
  if (k === "range") { range = v; save(k, v); seg(k, v); loadValue(); }
  if (k === "lines") { lines = v; save(k, v); seg(k, v); renderValue(); }
});
$("filterbtn").onclick = () => $("filters").showModal();
$("reset").onclick = () => { for (const f of FILTERS) $(f).value = f === "kind" ? "all" : ""; $("batch").value = ""; load(false); };
$("active").onclick = (e) => { const b = e.target.closest("[data-f]"); if (!b) return; const f = b.dataset.f; if (f === "shared") $("shared").checked = false; else $(f).value = f === "kind" ? "all" : ""; load(false); };
$("more").onclick = () => load(true);
$("grid").onclick = (e) => { const c = e.target.closest(".tile"); if (c) openItem(+c.dataset.i); };
$("tablewrap").onclick = (e) => { const r = e.target.closest("tr.r"); if (r) openItem(+r.dataset.i); };
$("detail").addEventListener("click", (e) => { const id = e.target.id; if (id === "dclose") closeDetail(); else if (id === "dback") goBack(); else if (id === "dprev") step(-1); else if (id === "dnext") step(1); });
$("file").onchange = (e) => { addCards([...e.target.files]); e.target.value = ""; };
addEventListener("dragover", (e) => e.preventDefault());
addEventListener("drop", (e) => { e.preventDefault(); if (!dead && e.dataTransfer.files.length) addCards([...e.dataTransfer.files]); });
addEventListener("keydown", (e) => { if (dead || $("detail").hidden || document.querySelector("dialog[open]") || /INPUT|SELECT/.test(e.target.tagName)) return; if (e.key === "Escape") closeDetail(); if (trail.length === 1) { if (e.key === "ArrowLeft") step(-1); if (e.key === "ArrowRight") step(1); } });

// ---- value: worth now, worth before, what moved ----
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const fmtDay = (d) => { if (!d) return ""; const [y, m, dd] = d.split("-").map(Number); return `${dd} ${MONTHS[m - 1]}${y !== new Date().getFullYear() ? " " + y : ""}`; };
const dayNum = (d) => Date.UTC(...d.split("-").map((x, k) => (k === 1 ? +x - 1 : +x))) / 864e5;
// A change is always a triangle, a sign and a figure: never colour alone.
function chg(delta, base, each) {
  if (delta == null || Math.abs(delta) < 0.005) return '<span class="chg flat">no change</span>';
  const up = delta > 0, pct = base > 0 ? ` (${Math.abs((delta / base) * 100).toFixed(Math.abs(delta / base) < 0.1 ? 1 : 0)}%)` : "";
  return `<span class="chg ${up ? "up" : "down"}"><i>${up ? "▲" : "▼"}</i>${up ? "+" : "−"}${money(Math.abs(delta))}${each ? " each" : ""}${pct}</span>`;
}
function niceStep(span) { const raw = span / 4 || 1, p = 10 ** Math.floor(Math.log10(raw)), f = raw / p; return (f < 1.5 ? 1 : f < 3.5 ? 2 : f < 7.5 ? 5 : 10) * p; }
// Lines on one dollar axis. series = [{name, color, vals}]. A price holds until the day it changes (unchanged days
// are not stored), so the line is a step. Days before the cards were scanned are drawn fainter. Hover or touch for
// the day's figures.
function lineChart(el, days, series, o = {}) {
  el.innerHTML = "";
  if (!days.length || !series.length) return;
  const small = !!o.small, many = series.length > 1, W = el.clientWidth || 600, H = el.clientHeight || 220, L = small ? 4 : 8, R = small ? 4 : 64, T = small ? 10 : 22, B = small ? 18 : 26;
  const inR = (d) => d && d >= days[0] && d <= days[days.length - 1], mark = o.mark && inR(o.mark.day) ? o.mark : null, scan = inR(o.scanDay) && o.scanDay > days[0] ? o.scanDay : null;
  const all = series.flatMap((s) => s.vals).concat(mark ? [mark.v] : []);
  let lo = many ? 0 : Math.min(...all), hi = Math.max(...all);
  if (hi - lo < Math.max(0.5, hi * 0.01)) { const pad = Math.max(0.5, hi * 0.02); lo -= pad; hi += pad; }
  const st = niceStep(hi - lo); lo = Math.max(0, Math.floor(lo / st) * st); hi = Math.ceil(hi / st) * st;
  const x0 = dayNum(days[0]), x1 = dayNum(days[days.length - 1]), one = days.length === 1;
  const X = (d) => (one ? L + (W - L - R) / 2 : L + ((dayNum(d) - x0) / (x1 - x0)) * (W - L - R)), Y = (v) => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
  const xs = days.map(X), cut = scan ? days.findIndex((d) => d >= scan) : 0;
  let g = "";
  for (let v = lo; v <= hi + st / 2; v += st) g += `<line class="grid" x1="${L}" x2="${W - R}" y1="${Y(v)}" y2="${Y(v)}"/>` + (small ? "" : `<text x="${W - R + 8}" y="${Y(v) + 4}">${money(v).replace(/\.00$/, "")}</text>`);
  const path = (vals, a, b) => { let d = b > a ? `M${xs[a].toFixed(1)} ${Y(vals[a]).toFixed(1)}` : "";
    for (let k = a + 1; k <= b; k++) d += `H${xs[k].toFixed(1)}V${Y(vals[k]).toFixed(1)}`;
    return d; };
  const lines = series.map((s) => { const end = days.length - 1;
    return `<g style="--c:${s.color}">${cut > 0 ? `<path class="ln pre" d="${path(s.vals, 0, cut)}"/>` : ""}<path class="ln" d="${path(s.vals, Math.max(0, cut), end)}"/>` +
      (days.length <= (small ? 12 : 40) ? s.vals.map((v, k) => `<circle class="dot" cx="${xs[k]}" cy="${Y(v)}" r="${small ? 3 : 4}"/>`).join("") : `<circle class="dot" cx="${xs[end]}" cy="${Y(s.vals[end])}" r="4"/>`) +
      (many && series.length <= 4 ? `<text class="end" x="${xs[end] - 8}" y="${Y(s.vals[end]) - 9}" text-anchor="end">${h(s.name)}</text>` : "") + "</g>"; }).join("");
  const ticks = one ? [0] : days.length < 4 || small ? [0, days.length - 1] : [0, Math.floor((days.length - 1) / 2), days.length - 1];
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img">${g}` +
    (scan && !small ? `<line class="rule" x1="${X(scan)}" x2="${X(scan)}" y1="${T - 6}" y2="${H - B}"/><text class="end" x="${X(scan) + 6}" y="${T - 8}">scanned ${fmtDay(scan)}</text>` : "") + lines +
    (mark ? `<g class="mk"><title>${h(mark.label)}: ${money(mark.v)}, ${fmtDay(mark.day)}</title><rect x="${X(mark.day) - 5}" y="${Y(mark.v) - 5}" width="10" height="10" transform="rotate(45 ${X(mark.day)} ${Y(mark.v)})"/><text x="${X(mark.day) + 12}" y="${Y(mark.v) + 18}">${h(mark.label)} ${money(mark.v)}</text></g>` : "") +
    ticks.map((k) => `<text x="${xs[k]}" y="${H - 6}" text-anchor="${k === 0 && !one ? "start" : k === days.length - 1 && !one ? "end" : "middle"}">${fmtDay(days[k])}</text>`).join("") +
    `<line class="cross" y1="${T}" y2="${H - B}" hidden/>${series.map((s) => `<circle class="dot hov" style="--c:${s.color}" r="5" hidden/>`).join("")}</svg><div class="tip" hidden></div>`;
  const svg = el.firstChild, cross = svg.querySelector(".cross"), hov = [...svg.querySelectorAll(".hov")], tip = el.lastChild;
  const move = (e) => {
    const bx = svg.getBoundingClientRect(), mx = ((e.clientX - bx.left) / bx.width) * W;
    let k = 0; xs.forEach((x, j) => { if (Math.abs(x - mx) < Math.abs(xs[k] - mx)) k = j; });
    cross.setAttribute("x1", xs[k]); cross.setAttribute("x2", xs[k]); cross.removeAttribute("hidden");
    hov.forEach((c, j) => { c.setAttribute("cx", xs[k]); c.setAttribute("cy", Y(series[j].vals[k])); c.removeAttribute("hidden"); });
    tip.innerHTML = `<span>${fmtDay(days[k])}</span>` + series.map((s) => `<b>${many ? `<i style="--c:${s.color}"></i>${h(s.name)} ` : ""}${money(s.vals[k])}</b>`).join("");
    tip.hidden = false; tip.style.left = Math.min(Math.max((xs[k] / W) * bx.width, 70), bx.width - 70) + "px";
    tip.style.top = (Math.min(...series.map((s) => Y(s.vals[k]))) / H) * bx.height + "px";
  };
  svg.addEventListener("pointermove", move); svg.addEventListener("pointerdown", move);
  svg.addEventListener("pointerleave", () => { cross.setAttribute("hidden", ""); hov.forEach((c) => c.setAttribute("hidden", "")); tip.hidden = true; });
}
function spark(vals, color) {
  if (!vals || vals.length < 2) return "";
  const lo = Math.min(...vals), hi = Math.max(...vals), sp = hi - lo || 1;
  return `<svg class="spark" viewBox="0 0 120 28" preserveAspectRatio="none" style="--c:${color}" aria-hidden="true"><path vector-effect="non-scaling-stroke" d="${vals.map((v, k) => (k ? "L" : "M") + ((k / (vals.length - 1)) * 116 + 2).toFixed(1) + " " + (hi === lo ? 14 : 24 - ((v - lo) / sp) * 20).toFixed(1)).join("")}"/></svg>`;
}
let lines = pref("lines", ["total", "each"], "total"), vsort = { k: "value", desc: true }, vrows = [], vtotal = 0, vcseq = 0;
function setView() {
  seg("view", view); document.body.classList.toggle("v-value", view === "value"); $("value").hidden = view !== "value";
  closeDetail();
  if (view === "value") { seg("range", range); seg("lines", lines); loadValue(); }
}
async function loadValue(poll) {
  const my = ++vseq, p = new URLSearchParams({ range }); if (owner) p.set("owner", owner);
  clearTimeout(loadValue.t);
  let r; try { r = await api("/api/sifter/value?" + p); } catch (e) { return toast("Could not work out the value: " + e.message); }
  if (my !== vseq || view !== "value") return;
  const same = poll === true && val && val.to === r.to && val.prices.checkedAt === r.prices.checkedAt && val.prices.state === r.prices.state;
  val = r; renderValue();
  if (!same) loadValueCards(false); // while prices are only being checked, keep the list and its "Show more" as they are
  if (r.prices.state === "refreshing") loadValue.t = setTimeout(() => loadValue(true), 2500);
}
async function loadValueCards(append) {
  const my = ++vcseq, p = new URLSearchParams({ range, sort: vsort.k, dir: vsort.desc ? "desc" : "asc", offset: append ? vrows.length : 0, limit: 50 });
  if (owner) p.set("owner", owner); if ($("vq").value.trim()) p.set("q", $("vq").value.trim());
  const r = await api("/api/sifter/value/cards?" + p).catch((e) => { toast(e.message); return null; });
  if (!r || my !== vcseq) return;
  vrows = append ? vrows.concat(r.items) : r.items; vtotal = r.total; renderValueCards();
}
const artSub = (m) => `${h(m.setAbbreviation || m.setName || "")}${m.cardNumber ? " #" + h(m.cardNumber) : ""}${isFoil(m) ? ", foil" : ""}`;
function renderValueCards() {
  const col = (k, t, cls) => `<th class="${cls || ""}"><button class="sortb${vsort.k === k ? " on" : ""}" data-k="${k}" aria-sort="${vsort.k === k ? (vsort.desc ? "descending" : "ascending") : "none"}">${t}${vsort.k === k ? (vsort.desc ? " ↓" : " ↑") : ""}</button></th>`;
  $("vtable").innerHTML = vrows.length ? `<table><thead><tr>${col("name", "Card")}${col("qty", "Copies", "n wide")}${col("now", "Price", "n wide")}${col("pct", "Change", "n")}<th class="wide">Trend</th>${col("value", "Worth", "n")}</tr></thead><tbody>` +
    vrows.map((m, j) => `<tr class="r" data-j="${j}"><td class="cardc"><div>${picture(m.cover, m.scryfall && m.scryfall.image_small, "")}<span><b>${h(m.name)}</b><span class="muted">${artSub(m)}<span class="narrow"> · ${m.qty > 1 ? m.qty + " × " : ""}${money(m.now)}</span></span></span></div></td><td class="n wide">${m.qty}</td><td class="n wide">${money(m.now)}</td><td class="n">${chg(m.each, m.then)}</td><td class="wide">${spark(m.spark, m.each < 0 ? "var(--down)" : m.each > 0 ? "var(--up)" : "var(--dim)")}</td><td class="n"><b>${money(m.value)}</b></td></tr>`).join("") + "</tbody></table>"
    : `<p class="muted">${$("vq").value.trim() ? "No card matches that." : "No priced cards here yet."}</p>`;
  $("vmore").hidden = vrows.length >= vtotal; $("vmore").textContent = `Show more (${count(vtotal - vrows.length)} left)`;
  $("vcount").textContent = vtotal ? `${plural(vtotal, "printing")}` : "";
}
function renderValue() {
  const r = val; if (!r) return;
  for (const p of r.people) if (!names.includes(p.owner)) names.push(p.owner);
  const sel = owner ? r.people.filter((p) => p.owner === owner) : r.people;
  const sum = (k) => sel.reduce((a, p) => a + p[k], 0);
  const i0 = range === "scan" ? 0 : Math.max(0, r.days.indexOf(r.from)), days = r.days.slice(i0);
  const now = sum("now"), then = sum("then");
  $("vlabel").textContent = !sel.length ? "No cards here yet" : owner ? (owner === me.name ? "Your cards are worth" : `${owner}'s cards are worth`) : r.people.length > 1 ? "All our cards are worth" : "The cards are worth";
  $("vbig").textContent = money(now);
  const first = r.days.length < 2 && range !== "scan", c = r.counts;
  $("vdelta").innerHTML = first ? '<span class="muted">Tracking starts today. Changes show from tomorrow.</span>'
    : `${chg(now - then, then)} <span class="muted">${range === "scan" ? "against the sorter's price on scan day" : "since " + fmtDay(r.from)}</span>` +
      `<div class="muted">${count(c.up)} printings up, ${count(c.down)} down, ${count(c.all - c.up - c.down)} unchanged</div>`;
  const pr = r.prices, at = pr.checkedAt ? new Date(pr.checkedAt * 1000) : null;
  const when = at ? (at.toDateString() === new Date().toDateString() ? "today " : fmtDay(at.toISOString().slice(0, 10)) + " ") + at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
  $("vstatus").textContent = !pr.live ? "Price checks are switched off on this copy." : pr.state === "refreshing" ? `Checking today's prices… ${count(pr.done)} of ${count(pr.of)}`
    : pr.state === "error" ? `Scryfall did not answer just now. Showing prices from ${fmtDay(r.to)}.` : when ? `Prices from Scryfall, checked ${when}.` : "Prices not checked yet.";
  $("refresh").hidden = !me.admin || !pr.live || pr.state === "refreshing";
  // the hand: the five dearest cards, dearest in the middle and on top
  const order = []; r.top.forEach((m, k) => (k % 2 ? order.unshift(m) : order.push(m)));
  const mid = (order.length - 1) / 2;
  $("vtop").innerHTML = order.map((m, k) => `<button class="tc" data-s="${h(m.stack)}" style="--r:${(k - mid) * 8}deg;--x:${(k - mid) * 50}px;--y:${Math.abs(k - mid) * 9}px;z-index:${10 - Math.round(Math.abs(k - mid) * 2)}" title="${h(m.name)}, ${money(m.now)}">${picture(m.cover, m.scryfall && m.scryfall.image_small, m.name)}</button>`).join("") +
    (r.top[0] ? `<div class="cap">Dearest: <b>${h(r.top[0].name)}</b> ${money(r.top[0].now)}</div>` : "");
  const sd = sel.map((p) => p.scanDay).filter(Boolean).sort(), oneDay = sd.length === sel.length && sd.length && sd[0] === sd[sd.length - 1];
  const each = lines === "each" && !owner && r.people.length > 1;
  document.querySelector('.seg[data-k="lines"]').hidden = !!owner || r.people.length < 2;
  const series = each ? r.people.map((p) => ({ name: p.owner, color: sleeve(p.owner), vals: r.series[p.owner].slice(i0) }))
    : [{ name: owner || "Everyone", color: owner ? sleeve(owner) : "var(--brass)", vals: days.map((_, k) => sel.reduce((a, p) => a + r.series[p.owner][i0 + k], 0)) }];
  lineChart($("vchart"), days, series, { scanDay: oneDay ? sd[0] : null, mark: oneDay && !each ? { day: sd[0], v: sum("scanned"), label: "Sorter's total" } : null });
  $("vlegend").innerHTML = each ? series.map((s) => `<span><i style="--c:${s.color}"></i>${h(s.name)}</span>`).join("") : "";
  const un = sum("untracked"), np = sum("unpriced");
  $("vnote").textContent = [r.days.length > 1 ? "The line prices the cards held today on each past day. Before the scan day it is fainter: the cards were not in the collection yet, and new sets often start high and settle." : "",
    range === "scan" && r.days.length > 1 ? "The headline compares today with what the sorter recorded on scan day (the diamond), which is a different price source." : "",
    un ? `${plural(un, "card")} ${un === 1 ? "uses" : "use"} the sorter's price because Scryfall has none.` : "", np ? `${plural(np, "card")} ${np === 1 ? "has" : "have"} no price at all.` : ""].filter(Boolean).join(" ");
  $("vpeople").innerHTML = r.people.length < 2 ? "" : `<table><thead><tr><th>Person</th><th class="n wide">Cards</th><th class="n">Worth now</th><th class="n">${range === "scan" ? "Since scanned" : "Since " + fmtDay(r.from)}</th><th class="wide"></th><th class="n wide">On scan day</th></tr></thead><tbody>` +
    r.people.map((p) => `<tr class="r${p.owner === owner ? " on" : ""}" data-o="${h(p.owner)}"><td class="nm"><i style="--c:${sleeve(p.owner)}"></i>${h(p.owner)}</td><td class="n wide">${count(p.cards)}</td><td class="n"><b>${money(p.now)}</b></td><td class="n">${chg(p.delta, p.then)}</td><td class="wide">${spark(r.series[p.owner].slice(i0), sleeve(p.owner))}</td><td class="n wide">${money(p.scanned)}</td></tr>`).join("") + "</tbody></table>";
  const strip = (list, none) => list.length ? list.map((m, j) => `<button class="mcard" data-j="${j}"><span class="pic">${picture(m.cover, m.scryfall && m.scryfall.image_small, "")}${m.qty > 1 ? `<span class="qty">${m.qty}</span>` : ""}</span><b>${h(m.name)}</b><span class="muted">${artSub(m)}</span>${chg(m.delta, m.then * m.qty)}<span class="muted">${money(m.then)} to ${money(m.now)}${m.qty > 1 ? " each" : ""}</span></button>`).join("") : `<p class="muted">${none}</p>`;
  $("vup").innerHTML = strip(r.up, first ? "Nothing to compare yet." : "Nothing has gone up.");
  $("vdown").innerHTML = strip(r.down, first ? "Nothing to compare yet." : "Nothing has gone down.");
}
function openMover(m) { if (!m) return; trail = [{ t: "mover" }]; showStack.again = null; showStack(m.stack, m); }
async function priceBox(key, my) {
  const r = await api("/api/sifter/price?key=" + encodeURIComponent(key)).catch(() => null), el = $("pbox");
  if (!r || my !== drawSeq || !el || r.now == null) return;
  const diff = r.scanPrice != null ? r.now - r.scanPrice : null, safe = (u) => okUrl(u) && h(u);
  el.className = "pbox";
  el.innerHTML = `<div class="rows"><span>${r.tracked ? "Now" : "The sorter's price"}</span><b>${money(r.now)}</b>` +
    (r.tracked && r.scanPrice != null ? `<span>When scanned${r.scanDay ? `, ${fmtDay(r.scanDay)}` : ""}</span><span>${money(r.scanPrice)}</span><span class="muted">Change since scanned</span><span>${chg(diff, r.scanPrice)}</span>` : "") + "</div>" +
    (r.history.length > 1 ? '<figure class="chart"></figure>' : r.tracked ? '<p class="muted">One price so far. The line grows a point each day the price is checked.</p>' : '<p class="muted">Scryfall has no price for this one, so it stays at what the sorter saw.</p>') +
    `<div class="links">${r.tcg ? `<a href="https://www.tcgplayer.com/product/${encodeURIComponent(r.tcg)}" target="_blank" rel="noopener noreferrer">TCGplayer</a>` : ""}${safe(r.uri) ? `<a href="${safe(r.uri)}" target="_blank" rel="noopener noreferrer">Scryfall</a>` : ""}</div>`;
  const fig = el.querySelector(".chart"); if (fig) lineChart(fig, r.history.map((x) => x.day), [{ name: "Price", color: "var(--brass)", vals: r.history.map((x) => x.usd) }], { small: true, scanDay: r.scanDay });
}
async function priceCheck(q) {
  const el = $("lres"); el.innerHTML = '<p class="muted">Asking Scryfall…</p>';
  let r; try { r = await api("/api/sifter/lookup?q=" + encodeURIComponent(q)); } catch (e) { if ($("lq").value.trim() === q) el.innerHTML = `<p class="muted">${h(e.message)}</p>`; return; }
  if ($("lq").value.trim() !== q) return;
  const have = (c) => { const tot = {}; for (const f of Object.values(c.have)) for (const [n, k] of Object.entries(f)) tot[n] = (tot[n] || 0) + k; const ns = Object.keys(tot).sort(byName); return ns.length ? ns.map((n) => `${h(n)} has ${tot[n]}`).join(", ") : "None of us has it"; };
  const FIN = { normal: "", foil: "foil ", etched: "etched " };
  el.innerHTML = r.items.length ? r.items.map((c) => `<div class="mrow">${picture(null, c.image_small, "")}<span class="t"><b>${okUrl(c.uri) ? `<a href="${h(c.uri)}" target="_blank" rel="noopener noreferrer">${h(c.name)}</a>` : h(c.name)}</b><span>${h(c.setName || c.set)} #${h(c.number)} · ${have(c)}</span></span><span class="d">${Object.keys(c.prices).length ? Object.entries(c.prices).map(([f, v], k) => (k ? `<span>${FIN[f]}${money(v)}</span>` : `<b>${FIN[f]}${money(v)}</b>`)).join("") : '<span>no price</span>'}</span></div>`).join("")
    : '<p class="muted">Scryfall found no card by that name. Try fewer words.</p>';
}
$("lform").onsubmit = (e) => { e.preventDefault(); const q = $("lq").value.trim(); if (q) priceCheck(q); };
$("vup").onclick = (e) => { const b = e.target.closest(".mcard"); if (b && val) openMover(val.up[+b.dataset.j]); };
$("vdown").onclick = (e) => { const b = e.target.closest(".mcard"); if (b && val) openMover(val.down[+b.dataset.j]); };
$("vtop").onclick = (e) => { const b = e.target.closest(".tc"); if (b && val) openMover(val.top.find((m) => m.stack === b.dataset.s)); };
$("vtable").onclick = (e) => {
  const sb = e.target.closest(".sortb"); if (sb) { vsort = { k: sb.dataset.k, desc: vsort.k === sb.dataset.k ? !vsort.desc : sb.dataset.k !== "name" }; return loadValueCards(false); }
  const t = e.target.closest("tr[data-j]"); if (t) openMover(vrows[+t.dataset.j]);
};
$("vmore").onclick = () => loadValueCards(true);
let vqt; $("vq").addEventListener("input", () => { clearTimeout(vqt); vqt = setTimeout(() => loadValueCards(false), 250); });
$("vpeople").onclick = (e) => { const t = e.target.closest("tr[data-o]"); if (!t) return; owner = owner === t.dataset.o ? "" : t.dataset.o; load(false); loadValue(); };
$("refresh").onclick = async () => { try { await api("/api/sifter/prices/refresh", { method: "POST", headers: { "X-Sifter": "1" } }); } catch (e) { return toast(e.message); } loadValue(); };
// Redraw when the chart's box changes: the window, or the drawer opening beside it.
let rs, lastW = 0; new ResizeObserver(() => { const w = $("vchart").clientWidth; if (w === lastW) return; lastW = w; clearTimeout(rs); rs = setTimeout(() => { if (view === "value" && val) renderValue(); }, 120); }).observe($("vchart"));

// ---- the door: the screen for someone not on the list, joining with an invite, and the People dialog ----
addEventListener("hashchange", () => { if (dead && /invite=/.test(location.hash)) location.reload(); }); // an invite link pasted into a tab already at the wall
function toastWall(msg) { let p = document.getElementById("pasteerr"); if (!p) { p = document.createElement("p"); p.id = "pasteerr"; p.className = "err"; p.setAttribute("role", "alert"); document.getElementById("pastef").append(p); } p.textContent = msg; }
function wall(title, body) { // the page stays in place underneath, hidden: nothing else on it has to know it is gone
  document.querySelector("main.wall")?.remove(); document.body.classList.add("walled");
  document.body.insertAdjacentHTML("beforeend", `<main class="wall"><p class="wallmark">Stacks</p><h2>${h(title)}</h2><div class="wallbody">${body}</div></main>`);
}
async function joinScreen(token) {
  let inv;
  try { inv = await api("/api/sifter/join", { headers: { "X-Invite": token } }); } catch (e) {
    return wall("This invite link is no longer good", "Each link works once and lasts two weeks. Ask for a fresh one.");
  }
  if (!inv.login) return wall("We can't tell who you are", "Stacks did not get a signed-in account with this visit. Close this tab, open the invite link again and sign in when asked.");
  wall("You're invited to Stacks", `<p>A shared shelf of our Magic cards: who has what, and what it's worth.</p>
    <form id="joinf"><p class="muted">Signed in as ${h(inv.login)}</p>
    ${inv.name ? `<p>You'll join as <b>${h(inv.name)}</b>.</p>` : `<label>Your name here<input id="joinname" type="text" maxlength="32" required autocomplete="given-name" placeholder="What your friends call you"></label>`}
    <p id="joinerr" class="err" role="alert" hidden></p><button class="btn primary">Join Stacks</button></form>`);
  const f = document.getElementById("joinf");
  f.onsubmit = async (ev) => {
    ev.preventDefault();
    const name = inv.name || document.getElementById("joinname").value.trim(), err = document.getElementById("joinerr");
    f.querySelector("button").disabled = true;
    try {
      await api("/api/sifter/join?name=" + encodeURIComponent(name), { method: "POST", headers: { "X-Sifter": "1", "X-Invite": token } });
      location.replace(location.pathname);
    } catch (e) { err.textContent = e.message.charAt(0).toUpperCase() + e.message.slice(1) + "."; err.hidden = false; f.querySelector("button").disabled = false; }
  };
}

// ---- requests: ask someone else for a card they have. Who is asking is the signed-in account; the page only names who is asked. ----
let reqs = { on: false, mine: [], forMe: [], waiting: 0, people: [] };
const REQ_STATE = { open: ["waiting for an answer", "wait"], accepted: ["said yes", ""], declined: ["said no", "no"], done: ["handed over", ""], cancelled: ["cancelled", "no"] };
const liveReq = (r) => r.status === "open" || r.status === "accepted";
const reqCard = (r) => `${r.qty} × <b>${h(r.name || "a card")}</b>`;
const reqSub = (r) => [`${r.setName || ""}${r.cardNumber ? " #" + r.cardNumber : ""}`, isFoil(r) ? r.printing : "", day(r.created)].filter(Boolean).map(h).join(" · ");
async function loadReqs() {
  if (dead) return;
  try { reqs = await api("/api/sifter/requests"); } catch { return; } // an older server, or a blip: the button just stays as it was
  $("reqbtn").hidden = !reqs.on; $("reqn").hidden = !reqs.waiting; $("reqn").textContent = reqs.waiting;
  $("reqbtn").title = reqs.waiting ? `${plural(reqs.waiting, "request")} waiting for your answer` : "Cards you asked for, and cards asked of you";
  if ($("req").open) drawReqs();
}
async function moveReq(id, status) {
  try { await api(`/api/sifter/requests/${encodeURIComponent(id)}/${status}`, { method: "POST", headers: { "X-Sifter": "1" } }); } catch (e) { toast(e.status === 404 ? "That request has already changed." : e.message); }
  await loadReqs();
}
// In the drawer for one printing: ask each other holder who has an account. `own` is {name: copies} for that printing.
function askBox(key, own, my) {
  const el = $("askbox"); if (!el || my !== drawSeq || !reqs.on || !me.name || !/^[pn]/.test(key)) return;
  const can = Object.keys(own).filter((n) => n.toLowerCase() !== me.name.toLowerCase() && reqs.people.some((p) => p.toLowerCase() === n.toLowerCase())).sort(byName);
  const live = reqs.mine.filter((r) => r.stack === key && liveReq(r));
  const free = can.filter((n) => !live.some((r) => r.to.toLowerCase() === n.toLowerCase()));
  if (!live.length && !free.length) { el.className = ""; el.innerHTML = ""; return; }
  el.className = "askbox";
  el.innerHTML = live.map((r) => `<p>You asked ${h(r.to)} for ${r.qty}: <b>${REQ_STATE[r.status][0]}</b>. <button type="button" class="link" data-rc="${h(r.id)}">Cancel request</button></p>`).join("") +
    (free.length ? `<form id="askf"><b>Ask for this card</b><div class="askrow"><label for="askwho">From</label><select id="askwho" aria-label="Ask whom">${free.map((n) => `<option value="${h(n)}">${h(n)} (has ${own[n]})</option>`).join("")}</select>
      <label for="askq">How many</label><input id="askq" type="number" inputmode="numeric" min="1" max="${own[free[0]]}" value="1" required></div>
      <input id="asknote" type="text" maxlength="200" placeholder="A note for them (optional)" autocomplete="off">
      <div class="askrow"><button class="btn primary">Send request</button></div></form>` : "");
  el.querySelectorAll("[data-rc]").forEach((b) => b.onclick = async () => { await moveReq(b.dataset.rc, "cancelled"); askBox(key, own, drawSeq); });
  const f = document.getElementById("askf"); if (!f) return;
  $("askwho").onchange = () => { $("askq").max = own[$("askwho").value]; if (+$("askq").value > own[$("askwho").value]) $("askq").value = own[$("askwho").value]; };
  f.onsubmit = async (ev) => {
    ev.preventDefault(); const who = $("askwho").value, btn = f.querySelector("button"); btn.disabled = true;
    try {
      await api("/api/sifter/requests", { method: "POST", headers: { "X-Sifter": "1", "content-type": "application/json" }, body: JSON.stringify({ stack: key, owner: who, qty: +$("askq").value || 1, note: $("asknote").value }) });
      toast(`Asked ${who}. They will see it under Requests.`);
    } catch (e) { toast(e.message.charAt(0).toUpperCase() + e.message.slice(1) + "."); btn.disabled = false; return; }
    await loadReqs(); if (my === drawSeq) askBox(key, own, my);
  };
}
function drawReqs() {
  const pill = (r) => `<span class="role ${REQ_STATE[r.status][1]}">${REQ_STATE[r.status][0]}</span>`;
  const note = (r) => (r.note ? `<span class="muted note">“${h(r.note)}”</span>` : "");
  const li = (r, text, acts) => `<li><div>${text}<span class="muted">${reqSub(r)}</span>${note(r)}</div><span class="acts">${acts}</span></li>`;
  const btn = (r, st, label) => `<button type="button" data-id="${h(r.id)}" data-st="${st}">${label}</button>`;
  const sorted = (l) => [...l].sort((a, b) => liveReq(b) - liveReq(a) || b.created - a.created);
  const forMe = sorted(reqs.forMe).map((r) => li(r, `<b>${h(r.from)}</b> asks for ${reqCard(r)}`,
    r.status === "open" ? btn(r, "accepted", "Yes") + btn(r, "declined", "No") : r.status === "accepted" ? btn(r, "done", "Handed over") + btn(r, "declined", "Can't after all") : pill(r)));
  const mine = sorted(reqs.mine).map((r) => li(r, `${reqCard(r)} from <b>${h(r.to)}</b> ${liveReq(r) ? pill(r) : ""}`, liveReq(r) ? btn(r, "cancelled", "Cancel") : pill(r)));
  $("reqbody").innerHTML = `<h2>Requests</h2><p class="muted">Ask for a card by opening it on someone else's shelf. Only the two of you (and whoever runs Stacks) can see a request.</p>
    <h3>Asked of you</h3>${forMe.length ? `<ul class="ppl">${forMe.join("")}</ul>` : '<p class="muted">Nobody has asked you for a card.</p>'}
    <h3>You asked for</h3>${mine.length ? `<ul class="ppl">${mine.join("")}</ul>` : '<p class="muted">You have not asked for anything yet.</p>'}`;
  $("reqbody").querySelectorAll("[data-st]").forEach((b) => b.onclick = () => { b.disabled = true; moveReq(b.dataset.id, b.dataset.st); });
}
$("reqbtn").onclick = () => { drawReqs(); $("req").showModal(); loadReqs(); };
$("reqclose").onclick = () => $("req").close();
document.addEventListener("visibilitychange", () => { if (!document.hidden) loadReqs(); });
setInterval(() => { if (!document.hidden && reqs.on) loadReqs(); }, 120000);

let fresh = null; // the invite link just made: shown once, never stored
const day = (t) => new Date(t * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
async function people_(path, ok) {
  try { const r = path ? await api(path, { method: "POST", headers: { "X-Sifter": "1" } }) : null; if (ok) ok(r); } catch (e) { toast(e.message); }
  drawPeople();
}
async function drawPeople() {
  const el = $("pplbody"); let d;
  try { d = await api("/api/sifter/people"); } catch (e) { el.innerHTML = `<h2>People</h2><p>${h(e.message)}</p>`; return; }
  const door = d.door === "cloudflare" ? "an emailed sign-in code" : "their Tailscale account";
  if (d.state === "file") { el.innerHTML = `<h2>People</h2><p>The guest list here is kept by hand in a file on the server (people.json), so invitations are switched off.</p>`; return; }
  if (d.state === "broken") { el.innerHTML = `<h2>People</h2><p>The accounts list on the server cannot be read, so nobody new can get in. Nothing is lost; it needs a look on the server.</p>`; return; }
  if (d.state === "off") {
    el.innerHTML = `<h2>People</h2><p>Right now anyone who can reach this page shares it, and anyone can add or re-file cards.</p>
      <p>Turn accounts on and only people you invite get in. Friends see everyone's cards and add only their own. You run it.</p>
      ${d.you ? `<form id="pplon"><p class="muted">You are signed in as ${h(d.you)}</p><label>Your name on the cards<input id="pplname" list="pplowners" type="text" maxlength="32" required autocomplete="off"></label>
        <datalist id="pplowners">${d.owners.map((o) => `<option value="${h(o)}">`).join("")}</datalist>
        <button class="btn primary">Turn accounts on</button></form>`
    : `<p class="err">This visit did not come with a signed-in account, so turning accounts on would lock you out. Open Stacks from a device signed in to Tailscale and try again.</p>`}`;
    const f = document.getElementById("pplon");
    if (f) { if (d.owners.length === 1) $("pplname").value = d.owners[0];
      f.onsubmit = (ev) => { ev.preventDefault(); people_("/api/sifter/people/on?name=" + encodeURIComponent($("pplname").value.trim()), () => location.reload()); }; }
    return;
  }
  const open = d.invites.filter((i) => i.state === "open"), free = d.owners.filter((o) => !d.people.some((p) => p.name.toLowerCase() === o.toLowerCase()));
  el.innerHTML = `<h2>People</h2><p class="muted">Only these accounts get in. Each signs in with ${door}; Stacks keeps no passwords.</p>
    <ul class="ppl">${d.people.map((p) => `<li><div><b>${h(p.name)}</b>${p.admin ? ` <span class="role">runs Stacks</span>` : p.canAdd ? "" : ` <span class="role">looks only</span>`}
      <span class="muted">${h(p.login)} · ${p.scans} card${p.scans === 1 ? "" : "s"}</span></div>
      ${p.login === d.you ? `<span class="muted">you</span>` : `<span class="acts"><button type="button" data-ad="${h(p.login)}" data-n="${h(p.name)}" data-on="${p.admin ? 0 : 1}">${p.admin ? "Stop running it" : "Let them run it"}</button><button type="button" data-rm="${h(p.login)}" data-n="${h(p.name)}">Remove</button></span>`}</li>`).join("")}</ul>
    <h3>Invite someone</h3>
    ${fresh ? `<div class="fresh"><p>Send this link to <b>${h(fresh.name || "your friend")}</b>. It works once, for whoever opens it first, and lasts two weeks. It is shown only now.</p>
      <div class="copy"><input id="ppllink" readonly value="${h(fresh.url)}" aria-label="Invite link"><button type="button" class="btn primary" id="pplcopy">Copy link</button></div></div>` : ""}
    <form id="pplinv"><label>Their name <span class="muted">(optional: leave empty and they pick)</span><input id="pplwho" list="pplfree" type="text" maxlength="32" autocomplete="off"></label>
      <datalist id="pplfree">${free.map((o) => `<option value="${h(o)}">`).join("")}</datalist>
      <label class="tick"><input id="pplcan" type="checkbox" checked> They can add their own cards</label>
      <button class="btn">Make an invite link</button></form>
    ${open.length ? `<h3>Links not used yet</h3><ul class="ppl">${open.map((i) => `<li><div><b>${h(i.name || "Anyone you send it to")}</b>
      <span class="muted">made ${day(i.created)} · good until ${day(i.expires)}${i.canAdd ? "" : " · looks only"}</span></div><button type="button" data-cx="${h(i.id)}">Cancel</button></li>`).join("")}</ul>` : ""}`;
  el.querySelectorAll("[data-rm]").forEach((b) => b.onclick = () => { if (confirm(`Remove ${b.dataset.n}? They lose access now. Their cards stay on the shelf.`)) people_("/api/sifter/people/remove?login=" + encodeURIComponent(b.dataset.rm)); });
  el.querySelectorAll("[data-ad]").forEach((b) => b.onclick = () => { if (b.dataset.on === "0" || confirm(`Let ${b.dataset.n} run Stacks too? They will be able to invite and remove people, and re-file anyone's cards.`)) people_("/api/sifter/people/admin?on=" + b.dataset.on + "&login=" + encodeURIComponent(b.dataset.ad)); });
  el.querySelectorAll("[data-cx]").forEach((b) => b.onclick = () => people_("/api/sifter/invites/" + b.dataset.cx + "/cancel"));
  document.getElementById("pplinv").onsubmit = (ev) => { ev.preventDefault(); const name = $("pplwho").value.trim();
    people_("/api/sifter/invites?can_add=" + ($("pplcan").checked ? 1 : 0) + (name ? "&name=" + encodeURIComponent(name) : ""), (r) => { fresh = { name, url: location.origin + "/stacks#invite=" + r.token }; }); };
  const cp = document.getElementById("pplcopy");
  if (cp) cp.onclick = async () => { const i = $("ppllink"); i.select(); try { await navigator.clipboard.writeText(i.value); cp.textContent = "Copied"; } catch { toast("Press Ctrl+C to copy the selected link"); } };
}
$("pplbtn").onclick = () => { fresh = null; $("pplbody").innerHTML = ""; $("ppl").showModal(); drawPeople(); };
$("pplclose").onclick = () => { fresh = null; $("ppl").close(); };

seg("group", group); seg("layout", layout); seg("art", art); showSegs(); fillSorts();
(async () => {
  const invite = new URLSearchParams(location.hash.slice(1)).get("invite"); // after the #: that part of an address is never sent to a server or written to its logs
  try { me = await api("/api/sifter/me"); } catch (e) {
    if (e.status !== 404) { dead = true; // 404 is an older server with one shared view; anything else means we do not know who this is
      if (e.status === 403 && invite) return joinScreen(invite);
      wall(e.status === 403 ? "You're not on the guest list yet" : "Stacks did not answer",
        e.status === 403 ? `<p>Stacks is invitation only. Ask whoever runs it for an invite link.</p>
          <form id="pastef"><label>Already have a link? Paste it here<input id="pastein" type="text" autocomplete="off" spellcheck="false" required></label><button class="btn primary">Use this link</button></form>` : h(e.message) + ". Reload to try again.");
      const pf = document.getElementById("pastef");
      if (pf) pf.onsubmit = (ev) => { ev.preventDefault(); const v = document.getElementById("pastein").value.trim(), m = /invite=([\w-]+)/.exec(v) || /^([\w-]{20,})$/.exec(v);
        if (!m) return toastWall("That does not look like an invite link."); if (location.hash === "#invite=" + m[1]) location.reload(); else location.hash = "invite=" + m[1]; };
      return;
    }
  }
  if (invite) history.replaceState(null, "", location.pathname); // already in: the link has done its job
  $("me").textContent = me.name ? "Hi, " + me.name : "";
  $("addbtn").hidden = !me.canAdd; $("exporter").hidden = !me.admin; $("pplbtn").hidden = !me.admin;
  if (me.name && !me.admin) owner = me.name; // a friend lands on their own cards
  await loadBatches().catch((e) => toast(e.message));
  await loadReqs();
  setView();
  load(false);
})();
