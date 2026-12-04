/* Roca Sifter scan-log exporter: panel. Needs fflate + sifter-core.js loaded first (extension does; console users paste all three). */
(function () {
  "use strict";
  if (window.__sifterExportPanel) return;
  window.__sifterExportPanel = true;
  const core = window.SifterCore, fflate = window.fflate;
  if (!core || !fflate) { console.error("sifter-export: sifter-core.js and fflate must load first"); return; }

  const host = document.createElement("div");
  host.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;font:14px system-ui,sans-serif";
  const root = host.attachShadow({ mode: "open" });
  root.innerHTML = `
  <style>
    *{box-sizing:border-box} button{font:inherit;cursor:pointer;border-radius:8px;border:1px solid #888;background:#fff;color:#111;padding:6px 10px}
    button.go{background:#1a6dff;border-color:#1a6dff;color:#fff} button:disabled{opacity:.5;cursor:default}
    #pill{border-radius:20px;background:#111;color:#fff;border:0;padding:10px 16px;box-shadow:0 2px 10px #0006}
    #panel{display:none;width:420px;max-height:80vh;overflow:auto;background:#fff;color:#111;border:1px solid #888;border-radius:12px;padding:14px;box-shadow:0 6px 24px #0007}
    h3{margin:0 0 6px;font-size:16px} .muted{color:#555;font-size:12px} .row{display:flex;gap:8px;align-items:center;margin:8px 0}
    input[type=text]{flex:1;padding:6px;border:1px solid #888;border-radius:6px;font:inherit}
    #list,#plist{max-height:200px;overflow:auto;border:1px solid #ccc;border-radius:6px;padding:4px}
    #list label,#plist label{display:flex;gap:8px;padding:3px 4px} #log{white-space:pre-wrap;font:12px ui-monospace,monospace;background:#f4f4f4;border-radius:6px;padding:6px;max-height:180px;overflow:auto}
    .bar{height:8px;background:#ddd;border-radius:4px;overflow:hidden} .bar i{display:block;height:100%;width:0;background:#1a6dff} .bad{color:#b00020}
  </style>
  <button id="pill">Sifter export</button>
  <div id="panel">
    <h3>Sifter scan-log export <span class="muted">v${core.VERSION}</span></h3>
    <div class="muted">Read-only. One zip per batch (data + every scan photo). Your login is the browser's own; nothing is read, stored or sent anywhere else.</div>
    <div class="row"><button id="find">Find batches</button><span class="muted" id="found"></span></div>
    <div id="list" hidden></div>
    <div class="muted" id="plabel" hidden>Pushed to inventory (last 120 days; no pricing detail, scans only where TCGplayer still has them)</div>
    <div id="plist" class="list" hidden></div>
    <div class="row"><input type="text" id="ids" placeholder="or batch ids, comma separated (e.g. 270975)"></div>
    <div class="row"><button class="go" id="run">Export</button><button id="cancel" disabled>Cancel</button><span class="muted" id="sel"></span></div>
    <div class="bar"><i id="fill"></i></div><div class="muted" id="stage"></div>
    <div id="log"></div>
    <div class="muted">Chrome may ask to allow multiple downloads: say yes.</div>
  </div>`;
  document.documentElement.appendChild(host);
  const $ = (id) => root.getElementById(id);
  $("pill").onclick = () => { const p = $("panel"); p.style.display = p.style.display === "block" ? "none" : "block"; };
  const logEl = $("log");
  const log = (m, cls) => { const d = document.createElement("div"); if (cls) d.className = cls; d.textContent = new Date().toLocaleTimeString() + " " + m; logEl.appendChild(d); logEl.scrollTop = logEl.scrollHeight; };

  const ex = core.createExporter({ fetch: window.fetch.bind(window), fflate, subtle: crypto.subtle, log });
  let ctl = null, pushed = {};

  function ids() {
    const picked = [...root.querySelectorAll("#list input:checked, #plist input:checked")].map((i) => i.value);
    const typed = $("ids").value.split(/[\s,]+/).filter(Boolean);
    return [...new Set([...picked, ...typed])];
  }
  const upd = () => { $("sel").textContent = ids().length + " selected"; };
  $("ids").oninput = upd;

  $("find").onclick = async () => {
    $("find").disabled = true; log("listing batches...");
    try {
      const bs = await ex.listBatches();
      const el = $("list"); el.hidden = false; el.textContent = "";
      for (const b of bs) {
        const l = document.createElement("label");
        const c = document.createElement("input"); c.type = "checkbox"; c.value = String(b.id); c.onchange = upd;
        l.append(c, document.createTextNode(`${b.id}  ${b.name || b.externalId || ""}  ${(b.createdAt || "").slice(0, 10)}`));
        el.appendChild(l);
      }
      $("found").textContent = bs.length + " batches (not yet pushed)";
      log("found " + bs.length + " batches");
      try {
        const ph = await ex.listPushed(); pushed = {};
        const pl = $("plist"); pl.textContent = "";
        for (const g of ph.batches) {
          pushed["pushed:" + g.id] = g;
          const l = document.createElement("label");
          const c = document.createElement("input"); c.type = "checkbox"; c.value = "pushed:" + g.id; c.onchange = upd;
          l.append(c, document.createTextNode(`${g.id}  ${g.name}  ${String(g.pushedAt).slice(0, 10)}  (${g.items.length} cards)`));
          pl.appendChild(l);
        }
        $("plabel").hidden = pl.hidden = !ph.batches.length;
        log("push history: " + ph.batches.length + " batches, " + (ph.total == null ? "?" : ph.total) + " cards" + (ph.unbatched ? ", " + ph.unbatched + " without a batch id" : ""));
      } catch (e) { log("could not read push history: " + e.message, "bad"); }
    } catch (e) { log("could not list batches: " + e.message, "bad"); }
    $("find").disabled = false; upd();
  };

  function save(name, bytes) {
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/zip" }));
    const a = document.createElement("a"); a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }

  $("run").onclick = async () => {
    const list = ids();
    if (!list.length) { log("pick or type at least one batch id", "bad"); return; }
    ctl = new AbortController(); $("run").disabled = true; $("cancel").disabled = false;
    for (const bid of list) {
      try {
        log("batch " + bid + ": starting");
        const run = bid.startsWith("pushed:") ? (o) => ex.exportPushed(pushed[bid], o) : (o) => ex.exportBatch(bid, o);
        const r = await run({
          signal: ctl.signal,
          onProgress: (p) => {
            $("stage").textContent = "batch " + bid + ": " + p.stage + (p.total ? " " + p.done + "/" + p.total : "");
            if (p.total) $("fill").style.width = Math.round((100 * p.done) / Math.max(1, p.total)) + "%";
          },
        });
        save(r.filename, r.bytes);
        const m = r.manifest, nf = m.failures.length;
        log(`batch ${bid}: saved ${r.filename} (${(r.bytes.length / 1048576).toFixed(1)} MB): ${m.counts.matched} matched, ${m.counts.unidentified} unidentified, ${m.counts.images} images, ${nf} failures`, nf ? "bad" : "");
        for (const f of m.failures.slice(0, 20)) log("  failed " + f.what + (f.id ? " " + f.id : "") + ": " + f.error, "bad");
      } catch (e) {
        log("batch " + bid + ": stopped: " + e.message, "bad");
        if (e instanceof core.AuthError || e.message === "cancelled") break;
      }
    }
    $("stage").textContent = "done"; $("run").disabled = false; $("cancel").disabled = true; ctl = null;
    log("requests made: " + ex.stats.requests + ", peak in flight: " + ex.stats.peak);
  };
  $("cancel").onclick = () => { if (ctl) ctl.abort(); };
})();
