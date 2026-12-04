/* Roca Sifter scan-log exporter: core (no DOM). Runs inside a logged-in sellerportal.tcgplayer.com tab.
 *
 * Every request goes through request(), which only lets through the read-only calls in ALLOW and holds
 * at most `concurrency` (4) in flight. Auth is the browser's own cookie session via credentials:"include":
 * this file never reads, logs or stores a cookie or token. Loaded as a content script (MAIN world) or
 * pasted into the DevTools console; also require()-able for tests (node --test).
 */
(function (root) {
  "use strict";
  const VERSION = "1.0.0";
  const API = "https://ql-api.tcgplayer.com";
  const ID = "[A-Za-z0-9_-]{1,64}";

  // The whole surface: reads and search POSTs only. Nothing that pushes, edits, deletes, stores or starts a job.
  const ALLOW = [
    ["POST", /^\/search\/batch\/summaries$/],
    ["POST", /^\/search\/push-history$/],
    ["GET", /^\/batch\/\d+$/],
    ["POST", new RegExp("^/search/batch/\\d+/(matched|unidentified)-items$")],
    ["GET", /^\/search\/batch\/\d+\/listing-price-total$/],
    ["GET", new RegExp("^/images/\\d+/" + ID + "/thumb\\.jpg$")],
  ];

  class AuthError extends Error {}
  class HttpError extends Error {
    constructor(msg, status) { super(msg); this.status = status; }
  }

  function check(method, url) {
    let u;
    if (typeof url !== "string" || /[\\\u0000-\u001f]/.test(url)) throw new Error("blocked: bad url");
    try { u = new URL(url, API); } catch (e) { throw new Error("blocked: bad url"); }
    if (u.username || u.password) throw new Error("blocked: credentials in url");
    if (/%2e|%2f|%5c/i.test(u.pathname)) throw new Error("blocked: encoded path characters");
    if (u.origin !== API) throw new Error("blocked: " + u.origin + " is not " + API);
    if (u.search || u.hash) throw new Error("blocked: query strings are not on the allowlist");
    if (!ALLOW.some(([m, re]) => m === method && re.test(u.pathname))) throw new Error("blocked: " + method + " " + u.pathname);
    return u.href;
  }

  const ITEM_KEYS = ["items", "matchedItems", "unidentifiedItems", "batchSummaries", "results", "data"];
  function pickItems(resp) {
    if (Array.isArray(resp)) return { key: null, items: resp };
    if (resp && typeof resp === "object") {
      for (const k of ITEM_KEYS) if (Array.isArray(resp[k])) return { key: k, items: resp[k] };
      for (const k of Object.keys(resp)) if (Array.isArray(resp[k]) && resp[k].every((x) => x && typeof x === "object")) return { key: k, items: resp[k] };
    }
    return { key: null, items: [] };
  }
  function totalOf(resp) {
    if (!resp || typeof resp !== "object") return null;
    for (const v of [resp.totalResults, resp.total, resp.paging && resp.paging.totalRecords, resp.paging && resp.paging.totalResults])
      if (Number.isFinite(v)) return v;
    return null;
  }

  function hex(buf) { return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join(""); }
  const enc = new TextEncoder();

  function createExporter(o) {
    const doFetch = o.fetch, fflate = o.fflate, subtle = o.subtle;
    const sleep = o.sleep || ((ms) => new Promise((r) => setTimeout(r, ms)));
    const concurrency = o.concurrency || 4, maxTries = o.maxTries || 5, log = o.log || (() => {});
    const now = o.now || (() => new Date());
    let active = 0, peak = 0, requests = 0;
    const waiters = [];
    const stats = { get peak() { return peak; }, get requests() { return requests; } };
    let pageBase = o.pageBase == null ? 1 : o.pageBase; // matched/unidentified paging is 1-based (verified live 2026-10-20)

    async function slot(fn) {
      while (active >= concurrency) await new Promise((r) => waiters.push(r));
      active++; peak = Math.max(peak, active);
      try { return await fn(); } finally { active--; const w = waiters.shift(); if (w) w(); }
    }

    // One allowlisted call with up to maxTries attempts; a slot is held through backoff so overload slows everything.
    function request(method, url, body, opt) {
      opt = opt || {};
      const href = check(method, url);
      return slot(async () => {
        for (let attempt = 1; ; attempt++) {
          if (opt.signal && opt.signal.aborted) throw new Error("cancelled");
          let res = null, err = null;
          requests++;
          try {
            res = await doFetch(href, {
              method, credentials: "include", signal: opt.signal, redirect: "error", // a redirect would carry the login elsewhere
              headers: body === undefined ? { accept: "application/json, image/*" } : { accept: "application/json", "content-type": "application/json" },
              body: body === undefined ? undefined : JSON.stringify(body),
            });
          } catch (e) { if (opt.signal && opt.signal.aborted) throw new Error("cancelled"); err = e; }
          if (res && res.ok) return opt.binary ? new Uint8Array(await res.arrayBuffer()) : res.json();
          if (res && (res.status === 401 || res.status === 403)) throw new AuthError("HTTP " + res.status + ": the portal session is not logged in (log in, then retry)");
          const retryable = !res || res.status === 429 || res.status >= 500;
          if (!retryable) throw new HttpError("HTTP " + res.status + " " + method + " " + new URL(href).pathname, res.status);
          if (attempt >= maxTries) throw new HttpError(res ? "HTTP " + res.status + " after " + attempt + " tries" : "network error after " + attempt + " tries: " + (err && err.message), res ? res.status : 0);
          const ra = res && res.headers && Number(res.headers.get("retry-after"));
          const wait = Math.min(30000, ra > 0 ? ra * 1000 : 1000 * 2 ** (attempt - 1)) + Math.floor(Math.random() * 250);
          log("retry " + attempt + " in " + wait + " ms (" + (res ? "HTTP " + res.status : "network") + ")");
          await sleep(wait);
        }
      });
    }

    // Pages through a search POST. page base (0 or 1) is detected on the first call and remembered.
    async function paged(path, extra, pageSize, opt) {
      const all = []; let first = null, key = null, total = null, prevFirst = null;
      for (let n = 0; n < 200; n++) {
        const call = (base) => request("POST", path, Object.assign({ page: base + n, pageSize, q: "" }, extra), opt);
        let resp = null, got = { items: [] };
        try { resp = await call(pageBase); got = pickItems(resp); }
        catch (e) { if (n !== 0 || !(e instanceof HttpError) || ![400, 404, 422].includes(e.status)) throw e; resp = null; }
        if (n === 0 && !got.items.length && (resp === null || (totalOf(resp) || 0) > 0)) { pageBase = pageBase ? 0 : 1; resp = await call(pageBase); got = pickItems(resp); }
        if (n === 0) { first = resp; key = got.key; total = totalOf(resp); }
        if (!got.items.length) break;
        const sig = JSON.stringify(got.items[0]);
        if (sig === prevFirst) break; // server ignored `page`: stop rather than loop
        prevFirst = sig;
        all.push(...got.items);
        if (total != null ? all.length >= total : got.items.length < pageSize) break;
      }
      return { items: all, key, total, meta: stripItems(first, key) };
    }
    function stripItems(resp, key) {
      if (!resp || typeof resp !== "object" || Array.isArray(resp)) return {};
      const m = Object.assign({}, resp); if (key) delete m[key]; return m;
    }

    async function listBatches(opt) {
      // the summaries endpoint ignores `page` (verified live): one call with a big pageSize covers every batch
      const r = await paged("/search/batch/summaries", {}, 100, opt);
      const pg = r.meta && r.meta.paging;
      if (pg && pg.hasNextPage && r.items.length >= 100) log("warning: more than 100 batches exist; only the newest 100 are listed (type older ids by hand)");
      return r.items;
    }

    async function exportBatch(batchId, opt) {
      opt = opt || {}; const bid = String(batchId);
      if (!/^\d{1,12}$/.test(bid)) throw new Error("bad batch id");
      const prog = opt.onProgress || (() => {});
      const failures = [];
      prog({ stage: "batch" });
      const batch = await request("GET", "/batch/" + bid, undefined, opt);
      const sortBody = { sortColumn: "sequenceId", sortDirection: "desc" };
      prog({ stage: "matched" });
      const matched = await paged("/search/batch/" + bid + "/matched-items", sortBody, 500, opt);
      prog({ stage: "unidentified" });
      const unident = await paged("/search/batch/" + bid + "/unidentified-items", sortBody, 500, opt);
      let priceTotal = null;
      try { priceTotal = await request("GET", "/search/batch/" + bid + "/listing-price-total", undefined, opt); }
      catch (e) { if (e instanceof AuthError) throw e; failures.push({ what: "listing-price-total", error: e.message }); }
      return build(bid, batch, matched, unident, priceTotal, failures, opt, "sellerportal.tcgplayer.com");
    }

    // Push history is item-level, newest first, 120 days. Group by the batch id carried in each imageUrl.
    async function listPushed(opt) {
      const r = await paged("/search/push-history", {}, 500, opt);
      const by = {}, seen = new Set(); let unbatched = 0;
      for (const it of r.items) {
        const m = /\/images\/(\d+)\/([A-Za-z0-9_-]{1,64})\/thumb\.jpg$/.exec(String(it.imageUrl || ""));
        if (!m) { unbatched++; continue; }
        const key = m[1] + "/" + m[2];
        if (seen.has(key)) continue; seen.add(key);
        const g = by[m[1]] || (by[m[1]] = { id: m[1], name: it.batchName || "", pushedAt: it.pushedAt || "", items: [] });
        g.items.push(Object.assign({ batchId: m[1], batchItemId: m[2] }, it));
      }
      return { batches: Object.values(by), unbatched, total: r.total };
    }

    async function exportPushed(group, opt) {
      opt = opt || {};
      const bid = String(group.id);
      if (!/^\d{1,12}$/.test(bid)) throw new Error("bad batch id");
      const batch = { id: Number(bid), name: group.name, source: "push-history", pushedAt: group.pushedAt };
      return build(bid, batch, { items: group.items, key: "results", total: group.items.length, meta: {} },
        { items: [], key: "results", total: 0, meta: {} }, null, [], opt, "sellerportal.tcgplayer.com (push-history)", "push-history");
    }

    async function build(bid, batch, matched, unident, priceTotal, failures, opt, source, kind) {
      const prog = opt.onProgress || (() => {});
      const items = [];
      for (const [k, set] of [["matched", matched], ["unidentified", unident]])
        for (const it of set.items) items.push({ kind: k, it });
      const files = {}, imgMeta = {};
      let done = 0;
      const inner = new AbortController();
      const outer = opt.signal;
      if (outer) outer.addEventListener("abort", () => inner.abort());
      opt = Object.assign({}, opt, { signal: inner.signal });
      let fatal = null;
      const fetchOne = async ({ kind: k, it }) => {
        if (fatal) return;
        const id = it.batchItemId == null ? null : String(it.batchItemId);
        if (!id || !new RegExp("^" + ID + "$").test(id)) { failures.push({ what: "item", kind: k, error: "no usable batchItemId" }); return; }
        if (!it.imageUrl) { failures.push({ what: "image", id, kind: k, error: "item has no imageUrl" }); return; }
        try {
          const bytes = await request("GET", it.imageUrl, undefined, Object.assign({}, opt, { binary: true }));
          if (bytes.length < 4 || bytes[0] !== 0xff || bytes[1] !== 0xd8) throw new Error("not a JPEG (" + bytes.length + " bytes)");
          files["images/" + id + ".jpg"] = [bytes, { level: 0 }];
          imgMeta[id] = { sha256: hex(await subtle.digest("SHA-256", bytes)), bytes: bytes.length };
        } catch (e) {
          if (e instanceof AuthError || e.message === "cancelled") { if (!fatal) { fatal = e; inner.abort(); } return; }
          failures.push({ what: "image", id, kind: k, error: e.message, _item: { kind: k, it } });
        }
        prog({ stage: "images", done: ++done, total: items.length });
      };
      prog({ stage: "images", done: 0, total: items.length });
      await Promise.all(items.map(fetchOne));
      if (fatal) throw fatal.message === "cancelled" || outer && outer.aborted ? new Error("cancelled") : fatal;

      // one more pass over failed images after a pause: overload is usually transient (a 404 is final and not retried)
      const retry = failures.filter((f) => f.what === "image" && f._item && !/HTTP 404/.test(f.error));
      if (retry.length) {
        log("retrying " + retry.length + " failed images after a pause");
        await sleep(o.retryPause == null ? 8000 : o.retryPause);
        for (const f of retry) failures.splice(failures.indexOf(f), 1);
        done -= retry.length;
        await Promise.all(retry.map((f) => fetchOne(f._item)));
        if (fatal) throw fatal.message === "cancelled" || outer && outer.aborted ? new Error("cancelled") : fatal;
      }
      for (const f of failures) delete f._item;

      const text = (v) => [enc.encode(JSON.stringify(v)), { level: 6 }];
      const manifest = {
        format: 1, batchId: bid, exporter: VERSION, exportedAt: now().toISOString(), source,
        counts: { matched: matched.items.length, unidentified: unident.items.length, images: Object.keys(imgMeta).length },
        totals: { matched: matched.total, unidentified: unident.total },
        images: imgMeta, failures,
      };
      if (kind) manifest.kind = kind;
      for (const [k, set] of [["matched", matched], ["unidentified", unident]])
        if (Number.isFinite(set.total) && set.total !== set.items.length)
          failures.push({ what: "items", error: k + ": portal reported " + set.total + " but " + set.items.length + " were collected" });
      files["manifest.json"] = text(manifest);
      files["batch.json"] = text(batch);
      files["matched.json"] = text({ itemsKey: matched.key, items: matched.items, meta: matched.meta });
      files["unidentified.json"] = text({ itemsKey: unident.key, items: unident.items, meta: unident.meta });
      if (priceTotal != null) files["listing-price-total.json"] = text(priceTotal);
      prog({ stage: "zip" });
      const zip = fflate.zipSync(files);
      return { filename: (kind === "push-history" ? "sifter-pushed-" : "sifter-batch-") + bid + ".zip", bytes: zip, manifest };
    }

    return { request, listBatches, listPushed, exportBatch, exportPushed, stats, get pageBase() { return pageBase; } };
  }

  const api = { VERSION, API, ALLOW, check, pickItems, createExporter, AuthError, HttpError };
  if (typeof module !== "undefined" && module.exports) module.exports = api; else root.SifterCore = api;
})(typeof self !== "undefined" ? self : this);
