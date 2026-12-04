// mtg-overlord PWA, mode A: one phone drives the table. State is always reduce(log).
import { reduce } from "/static/reducer.js";

// ---------- persistence ----------
const LS = {
  get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* full or blocked */ } },
};
// crypto.randomUUID exists only in secure contexts; the plain-http dev run on the tailnet IP is not one,
// and without this fallback the whole app was a blank page there. getRandomValues works everywhere.
function uuid() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
  const x = [...b].map((v) => v.toString(16).padStart(2, "0")).join("");
  return `${x.slice(0, 8)}-${x.slice(8, 12)}-${x.slice(12, 16)}-${x.slice(16, 20)}-${x.slice(20)}`;
}
const clientId = LS.get("ov.client_id", null) || (() => {
  const id = uuid(); LS.set("ov.client_id", id); return id;
})();
let clientSeq = LS.get("ov.seq", 0);
function nextSeq() { clientSeq += 1; LS.set("ov.seq", clientSeq); return clientSeq; }
const outbox = LS.get("ov.outbox", []);          // [{gid, ev}]
function saveOutbox() { LS.set("ov.outbox", outbox); }

// ---------- app state ----------
const app = document.getElementById("app");
const T = {                        // table-screen state
  gid: null, game: null, log: [], state: null, es: null,
  drafts: {},                      // seat -> {ev, timer}
  dmg: null,                       // {source, target} damage-from mode
  dismissed: new Set(),            // warning keys
  wake: null, clock: null, games: null,
};

// ---------- helpers ----------
function h(s) { return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
let toastTimer;
function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg; el.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { el.hidden = true; }, 2500);
}
function seatName(seat) {
  const s = T.state && T.state.seats.find((x) => x.seat == seat);
  return s ? s.name : `Seat ${seat}`;
}
function liveSeats() { return T.state.seats.filter((s) => !T.state.eliminated[String(s.seat)]); }
function fmtElapsed(sec) {
  sec = Math.max(0, Math.floor(sec));
  const hh = Math.floor(sec / 3600), mm = Math.floor((sec % 3600) / 60), ss = sec % 60;
  return (hh ? hh + ":" : "") + String(mm).padStart(2, "0") + ":" + String(ss).padStart(2, "0");
}
function sortLog() {
  T.log.sort((a, b) => {
    const as = a.server_seq, bs = b.server_seq;
    if (as != null && bs != null) return as - bs;
    if (as != null) return -1;
    if (bs != null) return 1;
    return (a.client_seq || 0) - (b.client_seq || 0);
  });
}
function rereduce() {
  sortLog();
  try { T.state = reduce(T.log); } catch (e) { console.error(e); toast("reduce failed: " + e.message); }
}

// ---------- events: emit, outbox, stream ----------
function makeEvent(type, payload) {
  return {
    event_id: uuid(), client_id: clientId, client_seq: nextSeq(),
    actor_seat: null, type, payload, created_at: Date.now() / 1000,
  };
}
function emit(type, payload) {
  flushDrafts();
  const ev = makeEvent(type, payload);
  T.log.push(ev);
  outbox.push({ gid: T.gid, ev }); saveOutbox();
  rereduce(); render(); drain();
  return ev;
}
let draining = false;
async function drain() {
  if (draining || !outbox.length) return;
  draining = true;
  try {
    while (outbox.length) {
      const { gid, ev } = outbox[0];
      let res;
      try {
        res = await fetch(`/api/games/${gid}/events`, {
          method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(ev),
        });
      } catch { break; }                         // offline: retry later
      if (res.ok) {
        const { server_seq } = await res.json();
        const local = gid === T.gid && T.log.find((e) => e.event_id === ev.event_id);
        if (local) local.server_seq = server_seq;
        outbox.shift(); saveOutbox();
      } else if (res.status === 400 || res.status === 404) {
        outbox.shift(); saveOutbox();
        if (gid === T.gid) { T.log = T.log.filter((e) => e.event_id !== ev.event_id); }
        toast(`Rejected: ${ev.type} (${res.status})`);
      } else { break; }                          // 5xx: retry later
    }
  } finally {
    draining = false;
    if (T.gid) { rereduce(); render(); }
    if (outbox.length) setTimeout(drain, 3000);
  }
}
function openStream() {
  closeStream();
  if (!T.gid) return;
  const last = Math.max(0, ...T.log.map((e) => e.server_seq || 0));
  const es = new EventSource(`/api/games/${T.gid}/stream?after=${last}`);
  es.addEventListener("ev", (m) => {
    const row = JSON.parse(m.data);
    const local = T.log.find((e) => e.event_id === row.event_id);
    if (local) { local.server_seq = row.server_seq; }
    else { T.log.push(row); }
    rereduce(); render();
  });
  es.onerror = () => { /* EventSource retries by itself; visibilitychange covers CLOSED */ };
  T.es = es;
}
function closeStream() { if (T.es) { T.es.close(); T.es = null; } }

// ---------- life coalescing (700 ms idle -> one life_delta) ----------
function lifeTap(seat, delta) {
  const k = String(seat);
  let d = T.drafts[k];
  if (!d) {
    const ev = makeEvent("life_delta", { target_seat: seat, delta: 0, kind: "life" });
    ev._draft = true; T.log.push(ev);
    d = T.drafts[k] = { ev, timer: null };
  }
  d.ev.payload.delta += delta;
  clearTimeout(d.timer);
  d.timer = setTimeout(() => commitDraft(k), 700);
  rereduce();
  if (hold) {   // patch the number in place; full render on release (a re-render would kill the pressed button)
    const el = app.querySelector(`.tile[data-seat="${seat}"] .life`);
    if (el) { el.textContent = T.state.life[k]; el.classList.toggle("low", T.state.life[k] <= 10); }
    hold.dirty = true;
  } else render();
}
function commitDraft(k) {
  const d = T.drafts[k]; if (!d) return;
  clearTimeout(d.timer); delete T.drafts[k];
  delete d.ev._draft;
  if (d.ev.payload.delta === 0) { T.log = T.log.filter((e) => e !== d.ev); rereduce(); render(); return; }
  outbox.push({ gid: T.gid, ev: d.ev }); saveOutbox(); drain();
}
function flushDrafts() { for (const k of Object.keys(T.drafts)) commitDraft(k); }

// ---------- hold-to-repeat ----------
let hold = null;
function startHold(fn) {
  stopHold(); hold = {}; fn();
  hold.t = setTimeout(() => { hold.i = setInterval(fn, 110); }, 450);
}
function stopHold() {
  if (!hold) return;
  clearTimeout(hold.t); clearInterval(hold.i);
  const dirty = hold.dirty; hold = null;
  if (dirty) render();
}
document.addEventListener("pointerup", stopHold);
document.addEventListener("pointercancel", stopHold);
document.addEventListener("contextmenu", (e) => { if (e.target.closest(".tile")) e.preventDefault(); });

// ---------- sheet (modal) ----------
function sheet(html, wire) {
  const ov = document.createElement("div");
  ov.className = "overlay";
  ov.innerHTML = `<div class="sheet">${html}</div>`;
  ov.addEventListener("click", (e) => { if (e.target === ov) ov.remove(); });
  document.body.appendChild(ov);
  wire(ov, () => ov.remove());
  return ov;
}
function menuSheet(title, items) {   // items: [{label, cls?, fn}]
  sheet(`<h3>${h(title)}</h3><div class="actions">${items.map((it, i) =>
    `<button class="${it.cls || ""}" data-i="${i}">${h(it.label)}</button>`).join("")}</div>`,
  (ov, close) => ov.querySelectorAll("[data-i]").forEach((b) =>
    b.addEventListener("click", () => { close(); items[+b.dataset.i].fn(); })));
}
// ---------- judge (stage 3) ----------
// Two calls: search only (instant), then the model's answer (seconds). The rules show first.
const J = { q: "", res: null, answer: null, busy: false, paint: () => {} };   // paint: the open sheet's, or a no-op
function citeHtml(text) {
  return h(text).replace(/\b(\d{3}\.\d+[a-z]?)\b/g, '<b class="cite">$1</b>');
}
function judgeBody() {
  const r = J.res;
  if (!r) return J.busy ? "<p class='sub'>Searching the rules…</p>"
    : J.answer && J.answer.note ? `<p class="offline">${h(J.answer.note)}</p>` : "";
  const ans = J.busy ? "<p class='sub'>The judge is thinking…</p>"
    : J.answer && J.answer.answer ? `<div class="answer">${citeHtml(J.answer.answer)}</div>`
    : J.answer && J.answer.note ? `<p class="offline">${h(J.answer.note)}</p>` : "";
  const cites = J.answer && J.answer.citations && J.answer.citations.length ? `<div class="cites">${J.answer.citations.map((c) =>
    `<div class="rule"><b class="cite">${h(c.num)}</b> ${c.text ? h(c.text) : "<span class='offline'>⚠ not a rule in this CR. Ignore this citation.</span>"}${c.text && !c.in_context ? " <span class='offline'>⚠ not among the rules it was given</span>" : ""}</div>`).join("")}</div>` : "";
  const cards = r.cards.map((c) => `<div class="card"><b>${h(c.name)}</b> <span class="sub">${h(c.mana || "")}</span>
    <div class="sub">${h(c.type)}${c.pt ? " · " + h(c.pt) : ""} · Commander: ${h(c.commander.replace("_", " "))}</div>
    <div class="otext">${h(c.text)}</div>
    ${c.rulings.length ? `<div class="sub">${c.rulings.map(([d, t]) => `<div>· ${h(d)}: ${h(t)}</div>`).join("")}</div>` : ""}</div>`).join("");
  const rules = r.rules.map((x) => `<div class="rule"><b class="cite">${h(x.num)}</b> ${h(x.text)}</div>`).join("");
  return `${ans}${cites}
    <details ${J.answer && J.answer.answer ? "" : "open"}><summary>Rules it found (${r.rules.length})${r.cards.length ? ` · cards (${r.cards.length})` : ""}</summary>${cards}${rules}</details>
    ${r.cards.length ? "" : `<p class="sub small">Card not found? Put its name in "quotes".</p>`}
    <p class="sub small">Comprehensive Rules effective ${h(r.cr_date)} · card data ${h(r.card_date)}. Check the rule text; the judge can be wrong.</p>`;
}
async function judgeAsk(q) {
  J.q = q; J.res = null; J.answer = null; J.busy = true; J.paint();
  // the server gives the model 120 s; a dropped connection must not leave Ask disabled forever
  const post = (llm) => fetch("/api/judge", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question: q, llm }), signal: AbortSignal.timeout(150000) }).then(async (res) => {
    if (!res.ok) {
      const d = (await res.json().catch(() => ({}))).detail;
      throw new Error(Array.isArray(d) ? d.map((x) => x.msg).join("; ") : d || res.status);
    }
    return res.json();
  });
  try {
    J.res = await post(false); J.paint();
    const a = await post(true);
    if (J.q === q) { J.answer = a; J.res = a; }
  } catch (e) {
    if (J.q === q) J.answer = { note: "Could not reach the judge: " + e.message };
  }
  if (J.q === q) { J.busy = false; J.paint(); }
}
function judgeSheet() {
  sheet(`<div class="judge"><h3>Ask the judge</h3>
    <textarea id="jq" rows="3" maxlength="500" placeholder="e.g. How much tax the third time I cast Korvold?">${h(J.q)}</textarea>
    <div class="confirm"><button class="primary" id="jask">Ask</button></div>
    <div id="jout">${judgeBody()}</div></div>`, (ov) => {
    // A request outlives the sheet that started it: the latest open sheet takes over painting.
    const paint = () => { if (!ov.isConnected) return; ov.querySelector("#jout").innerHTML = judgeBody(); ov.querySelector("#jask").disabled = J.busy; };
    J.paint = paint;
    const go = () => { const q = ov.querySelector("#jq").value.trim(); if (q.length >= 3 && !J.busy) judgeAsk(q); };
    ov.querySelector("#jask").onclick = go;
    ov.querySelector("#jq").addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); go(); } });
    paint();
    if (!J.q) ov.querySelector("#jq").focus();
  });
}
function pickSeat(title, allowNone, fn) {
  const items = T.state.seats.map((s) => ({ label: s.name, fn: () => fn(s.seat) }));
  if (allowNone) items.push({ label: "Nobody", fn: () => fn(null) });
  menuSheet(title, items);
}

// ---------- game actions ----------
function passTurn() {
  const live = liveSeats(); if (!live.length) return;
  const idx = live.findIndex((s) => s.seat == T.state.active_seat);
  const next = live[(idx + 1) % live.length];
  emit("turn_pass", { turn_number: T.state.turn + 1, active_seat: next.seat });
}
function undo() {
  flushDrafts();
  const undone = new Set(T.log.filter((e) => e.type === "undo").map((e) => e.payload.target));
  const cand = [...T.log].reverse().find((e) =>
    e.client_id === clientId && e.type !== "undo" && e.type !== "game_started" && !undone.has(e.event_id));
  if (!cand) { toast("Nothing to undo"); return; }
  emit("undo", { target: cand.event_id });
  toast(`Undid ${cand.type.replace("_", " ")}`);
}
function eliminate(seat, cause) {
  const finish = (by, c) => emit("elimination", { seat, by_seat: by, cause: c });
  const ask = (c) => pickSeat(`${seatName(seat)} eliminated by`, true, (by) => finish(by, c));
  if (cause) ask(cause);
  else menuSheet(`Eliminate ${seatName(seat)} — cause`,
    ["damage", "commander", "poison", "concede", "other"].map((c) => ({ label: c, fn: () => ask(c) })));
}
function endGame() {
  pickSeat("Winner", true, (w) => emit("game_end", { winner_seat: w }));
}
function tileMenu(seat) {
  const k = String(seat), st = T.state;
  const dmg = Object.entries(st.cmd_damage[k] || {}).filter(([, v]) => v > 0)
    .map(([s, v]) => `${seatName(s)} ${v}`).join(", ");
  menuSheet(`${seatName(seat)} · life ${st.life[k]} · tax ${st.tax[k]}${dmg ? " · cmd dmg: " + dmg : ""}`, [
    { label: `Commander cast (casts: ${st.casts[k]})`, fn: () => emit("commander_cast", { seat }) },
    { label: "Reset commander tax", fn: () => emit("commander_tax_reset", { seat }) },
    { label: `Poison +1 (now ${st.poison[k]})`, fn: () => emit("poison_delta", { target_seat: seat, delta: 1 }) },
    { label: "Poison −1", fn: () => emit("poison_delta", { target_seat: seat, delta: -1 }) },
    { label: "Damage from this seat…", fn: () => { T.dmg = { source: seat, target: null }; render(); } },
    { label: st.monarch == seat ? "Remove monarch" : "Make monarch", fn: () => emit("monarch", { seat: st.monarch == seat ? null : seat }) },
    { label: st.initiative == seat ? "Remove initiative" : "Give initiative", fn: () => emit("initiative", { seat: st.initiative == seat ? null : seat }) },
    { label: "Set life…", fn: () => setLife(seat) },
    st.eliminated[k] ? { label: "Un-eliminate (undo only)", fn: () => toast("Use Undo") }
      : { label: "Eliminate…", cls: "danger", fn: () => eliminate(seat) },
  ]);
}
function setLife(seat) {
  const cur = T.state.life[String(seat)];
  sheet(`<h3>Set ${h(seatName(seat))} life (now ${cur})</h3>
    <input type="number" inputmode="numeric" id="lifev" value="${cur}">
    <div class="confirm"><button class="cancel">Cancel</button><button class="primary ok">Set</button></div>`,
  (ov, close) => {
    ov.querySelector(".cancel").onclick = close;
    ov.querySelector(".ok").onclick = () => {
      const v = parseInt(ov.querySelector("#lifev").value, 10);
      if (!Number.isNaN(v) && v !== cur) emit("life_delta", { target_seat: seat, delta: v - cur, kind: "other" });
      close();
    };
  });
}
function damageSheet(source, target) {
  sheet(`<h3>${h(seatName(source))} → ${h(seatName(target))}</h3>
    <div class="quick">${[1, 2, 3, 4, 5, 6, 7, 8].map((n) => `<button data-n="${n}">${n}</button>`).join("")}</div>
    <input type="number" inputmode="numeric" id="amt" placeholder="amount" min="1">
    <div class="inline" style="margin-top:8px">
      <button class="kind primary" data-kind="commander">Commander</button>
      <button class="kind" data-kind="other">Other</button></div>
    <div class="confirm"><button class="cancel">Cancel</button><button class="primary ok">Apply</button></div>`,
  (ov, close) => {
    let kind = "commander";
    const amt = ov.querySelector("#amt");
    ov.querySelectorAll("[data-n]").forEach((b) => b.onclick = () => { amt.value = b.dataset.n; });
    ov.querySelectorAll(".kind").forEach((b) => b.onclick = () => {
      kind = b.dataset.kind;
      ov.querySelectorAll(".kind").forEach((x) => x.classList.toggle("primary", x === b));
    });
    ov.querySelector(".cancel").onclick = () => { close(); T.dmg = null; render(); };
    ov.querySelector(".ok").onclick = () => {
      const n = parseInt(amt.value, 10);
      if (!(n > 0)) { toast("Enter an amount"); return; }
      close(); T.dmg = null;
      if (kind === "commander") emit("commander_damage", { source_seat: source, target_seat: target, delta: n });
      else emit("life_delta", { target_seat: target, delta: -n, kind: "other", source_seat: source });
    };
  });
}
function tileTap(seat) {
  if (!T.dmg) return false;
  if (T.dmg.source == null) { T.dmg.source = seat; render(); return true; }
  if (seat == T.dmg.source) { toast("Pick a different target"); return true; }
  T.dmg.target = seat; render();
  damageSheet(T.dmg.source, seat);
  return true;
}

// ---------- warnings ----------
function warnings() {
  const st = T.state, out = [];
  for (const s of st.seats) {
    const k = String(s.seat);
    if (st.eliminated[k]) continue;
    if (st.life[k] <= 0) out.push({ key: `${k}:life`, seat: s.seat, cause: "damage", msg: `${s.name} is at ${st.life[k]} life` });
    if (st.poison[k] >= 10) out.push({ key: `${k}:poison`, seat: s.seat, cause: "poison", msg: `${s.name} has ${st.poison[k]} poison` });
    for (const [src, v] of Object.entries(st.cmd_damage[k] || {}))
      if (v >= 21) out.push({ key: `${k}:cmd:${src}`, seat: s.seat, cause: "commander", msg: `${s.name} took ${v} commander damage from ${seatName(src)}` });
  }
  return out.filter((w) => !T.dismissed.has(w.key));
}

// ---------- render ----------
function render() {
  if (hold) { hold.dirty = true; return; }   // never replace the DOM under a held button
  if (T.gid && T.state) renderTable(); else renderHome();
}
function renderHome() {
  const names = LS.get("ov.names", []);
  const n = +(app.dataset.n || LS.get("ov.n", 4));
  app.dataset.n = n;
  const seats = Array.from({ length: n }, (_, i) => {
    const keep = app.querySelectorAll(".seatrow")[i];
    const nm = keep ? keep.querySelector(".nm").value : (names[i] || "");
    const cm = keep ? keep.querySelector(".cm").value : "";
    return `<div class="seatrow"><input class="nm" list="names" placeholder="Player ${i + 1}" value="${h(nm)}" autocomplete="off">
      <input class="cm" placeholder="Commander (optional)" value="${h(cm)}" autocomplete="off"></div>`;
  }).join("");
  app.innerHTML = `<div class="home">
    <h1>Overlord</h1>
    <div class="row"><label>Seats</label><select id="nseats">${[2, 3, 4, 5, 6].map((x) => `<option ${x === n ? "selected" : ""}>${x}</option>`).join("")}</select>
      <label>Life</label><input id="life0" type="number" inputmode="numeric" value="${LS.get("ov.life", 40)}"></div>
    <datalist id="names">${names.map((x) => `<option value="${h(x)}">`).join("")}</datalist>
    ${seats}
    <button class="primary" id="start" style="width:100%;margin-top:8px">Start game</button>
    <button id="judge" style="width:100%;margin-top:8px">Ask the judge</button>
    ${outbox.length ? `<p class="offline">${outbox.length} unsent event(s) queued</p>` : ""}
    <h2>Recent games</h2>
    <div class="games" id="games">${gamesHtml()}</div>
  </div>`;
  app.querySelector("#nseats").onchange = (e) => { app.dataset.n = e.target.value; LS.set("ov.n", +e.target.value); renderHome(); };
  app.querySelector("#start").onclick = startGame;
  app.querySelector("#judge").onclick = judgeSheet;
  wireGameCards();
}
function gamesHtml() {
  if (T.games === null) return "<span class='sub'>loading…</span>";
  return T.games.length ? T.games.map(gameCard).join("") : "<span class='sub'>No games yet</span>";
}
function wireGameCards() {
  app.querySelectorAll("[data-open]").forEach((b) => b.onclick = () => { location.hash = `#/g/${b.dataset.open}`; });
}
function gameCard(g) {
  const names = (g.seats || []).map((s) => s.name).join(", ");
  const when = new Date(g.created_at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const sub = g.ended ? `Ended · winner ${g.winner == null ? "—" : (g.seats.find((s) => s.seat == g.winner) || {}).name || g.winner}` : `Turn ${g.turn} · in progress`;
  return `<div class="gamecard"><div class="meta"><div class="names">${h(names) || h(g.label || g.game_id)}</div>
    <div class="sub">${h(sub)} · ${h(when)}</div></div>
    <button data-open="${h(g.game_id)}">${g.ended ? "View" : "Resume"}</button></div>`;
}
async function loadGames() {
  try { T.games = await (await fetch("/api/games")).json(); } catch { T.games = []; }
  const list = !T.gid && app.querySelector("#games");   // patch the list only; a full render steals input focus
  if (list) { list.innerHTML = gamesHtml(); wireGameCards(); }
}
async function startGame() {
  const rows = [...app.querySelectorAll(".seatrow")];
  const seats = rows.map((r) => ({ name: r.querySelector(".nm").value.trim(), commander_name: r.querySelector(".cm").value.trim() || null }));
  if (seats.some((s) => !s.name)) { toast("Every seat needs a name"); return; }
  const starting_life = parseInt(app.querySelector("#life0").value, 10) || 40;
  LS.set("ov.life", starting_life);
  const recent = [...new Set([...seats.map((s) => s.name), ...LS.get("ov.names", [])])].slice(0, 24);
  LS.set("ov.names", recent);
  try {
    const res = await fetch("/api/games", { method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ seats, starting_life, client_id: clientId }) });
    if (!res.ok) throw new Error(res.status);
    const g = await res.json();
    location.hash = `#/g/${g.game_id}`;
  } catch (e) { toast("Could not create game: " + e.message); }
}

function renderTable() {
  const st = T.state, seats = st.seats;
  const warns = warnings();
  const active = seats.find((s) => s.seat == st.active_seat);
  const elapsed = T.game ? fmtElapsed(Date.now() / 1000 - T.game.created_at) : "";
  const tiles = seats.map((s) => {
    const k = String(s.seat), life = st.life[k], elim = st.eliminated[k];
    const cmd = Object.entries(st.cmd_damage[k] || {}).filter(([, v]) => v > 0);
    const cls = ["tile", s.seat == st.active_seat ? "active" : "", elim ? "eliminated" : "",
      T.dmg && T.dmg.source == s.seat ? "src" : "", T.dmg && T.dmg.source != null && T.dmg.source != s.seat ? "pick" : ""].join(" ");
    return `<div class="${cls}" data-seat="${s.seat}">
      <div class="head"><div class="who"><b>${h(s.name)}</b><i>${h(s.commander_name || "")}${elim ? " · out (" + h(elim.cause) + ")" : ""}</i></div>
        <div class="badges">${st.monarch == s.seat ? '<span class="badge monarch">M</span>' : ""}${st.initiative == s.seat ? '<span class="badge initiative">I</span>' : ""}</div>
        <button class="menu" data-menu="${s.seat}" aria-label="menu">⋯</button></div>
      <div class="body"><button class="pm" data-life="-1">−</button>
        <div class="life ${life <= 10 ? "low" : ""}">${life}</div>
        <button class="pm" data-life="1">+</button></div>
      <div class="foot"><span class="chip ${st.poison[k] >= 7 ? "hot" : ""}">☠ ${st.poison[k]}</span>
        <span class="chip">tax ${st.tax[k]}</span>
        ${cmd.map(([src, v]) => `<span class="chip ${v >= 15 ? "hot" : ""}">⚔ ${h(seatName(src))} ${v}</span>`).join("")}</div>
    </div>`;
  }).join("");
  app.innerHTML = `
    <div class="topbar">
      <div class="turn"><b>T${st.turn} · ${h(active ? active.name : "—")}${st.ended ? " · ENDED" : ""}</b>
        <span><span id="clock">${elapsed}</span>${outbox.length ? ` · <span class="offline">${outbox.length} queued</span>` : ""}</span></div>
      <div class="storm"><button data-storm="-1">−</button><b>${st.storm}</b><button data-storm="1">+</button></div>
      <button id="undo" title="Undo">↶</button>
      <button id="pass" class="primary" ${st.ended ? "disabled" : ""}>Pass</button>
      <button id="gmenu">⋯</button>
    </div>
    ${T.dmg ? `<div class="mode"><span>${T.dmg.source == null ? "Tap the source seat" : `From ${h(seatName(T.dmg.source))}: tap the target`}</span><button id="dmgcancel">Cancel</button></div>` : ""}
    ${warns.map((w) => `<div class="banner"><span>${h(w.msg)}</span><button data-elim="${w.seat}" data-cause="${w.cause}" data-key="${h(w.key)}">Eliminate</button><button data-dismiss="${h(w.key)}">✕</button></div>`).join("")}
    <div class="grid n${seats.length}">${tiles}</div>`;

  app.querySelector("#pass").onclick = passTurn;
  app.querySelector("#undo").onclick = undo;
  app.querySelectorAll("[data-storm]").forEach((b) => b.onclick = () => emit("storm_delta", { delta: +b.dataset.storm }));
  app.querySelector("#gmenu").onclick = gameMenu;
  const dc = app.querySelector("#dmgcancel"); if (dc) dc.onclick = () => { T.dmg = null; render(); };
  app.querySelectorAll("[data-elim]").forEach((b) => b.onclick = () => { T.dismissed.add(b.dataset.key); eliminate(+b.dataset.elim, b.dataset.cause); });
  app.querySelectorAll("[data-dismiss]").forEach((b) => b.onclick = () => { T.dismissed.add(b.dataset.dismiss); render(); });
  app.querySelectorAll(".tile").forEach((tile) => {
    const seat = +tile.dataset.seat;
    tile.querySelector("[data-menu]").onclick = (e) => { e.stopPropagation(); if (!tileTap(seat)) tileMenu(seat); };
    tile.querySelectorAll("[data-life]").forEach((b) => {
      const d = +b.dataset.life;
      b.addEventListener("pointerdown", (e) => { e.preventDefault(); if (tileTap(seat)) return; startHold(() => lifeTap(seat, d)); });
    });
    tile.addEventListener("click", (e) => { if (e.target.closest("button")) return; tileTap(seat); });
  });
}
function gameMenu() {
  menuSheet(`Game · turn ${T.state.turn}`, [
    { label: "Ask the judge…", fn: judgeSheet },
    { label: "Damage from…", fn: () => { T.dmg = { source: null, target: null }; render(); } },
    { label: "Assign monarch…", fn: () => pickSeat("Monarch", true, (s) => emit("monarch", { seat: s })) },
    { label: "Assign initiative…", fn: () => pickSeat("Initiative", true, (s) => emit("initiative", { seat: s })) },
    { label: "Set active seat…", fn: () => pickSeat("Active seat", false, (s) => emit("turn_pass", { turn_number: T.state.turn, active_seat: s })) },
    { label: "Add note…", fn: () => { const t = prompt("Note"); if (t) emit("note", { text: t }); } },
    { label: T.state.ended ? "Game already ended" : "End game…", cls: "danger", fn: () => { if (!T.state.ended) endGame(); } },
    { label: "Back to home", fn: () => { location.hash = ""; } },
  ]);
}

// ---------- screen lifecycle ----------
async function openGame(gid) {
  leaveTable();
  T.gid = gid; T.log = []; T.state = null; T.game = null; T.dismissed = new Set(); T.dmg = null;
  try {
    const res = await fetch(`/api/games/${gid}`);
    if (!res.ok) throw new Error(res.status);
    T.game = await res.json();
    T.log = T.game.events;
  } catch (e) { toast("Could not load game: " + e.message); location.hash = ""; return; }
  for (const o of outbox) if (o.gid === gid && !T.log.some((e) => e.event_id === o.ev.event_id)) T.log.push(o.ev);
  rereduce(); render();
  openStream(); drain(); acquireWake();
  T.clock = setInterval(() => {
    const c = document.getElementById("clock");
    if (c && T.game) c.textContent = fmtElapsed(Date.now() / 1000 - T.game.created_at);
  }, 1000);
}
function leaveTable() {
  flushDrafts(); closeStream(); clearInterval(T.clock); releaseWake();
  T.gid = null; T.state = null; T.game = null; T.log = [];
}
async function acquireWake() {
  if (!("wakeLock" in navigator) || !T.gid || document.visibilityState !== "visible") return;
  try { T.wake = await navigator.wakeLock.request("screen"); } catch { T.wake = null; }
}
function releaseWake() { if (T.wake) { T.wake.release().catch(() => {}); T.wake = null; } }
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") { flushDrafts(); return; }
  if (T.gid) {
    if (!T.es || T.es.readyState === EventSource.CLOSED) openStream();
    acquireWake();
  }
  drain();
});
window.addEventListener("online", drain);
window.addEventListener("beforeunload", flushDrafts);

function route() {
  const m = location.hash.match(/^#\/g\/([A-Za-z0-9_-]+)/);
  if (m) { if (m[1] !== T.gid) openGame(m[1]); }
  else { leaveTable(); render(); loadGames(); }
}
window.addEventListener("hashchange", route);
route();
drain();

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
}
