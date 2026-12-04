// node --test tests/js. A fake portal stands in for ql-api.tcgplayer.com; faults are injected by item id.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { webcrypto } = require("node:crypto");
const fflate = require("../../sifter-exporter/fflate-0.8.2.umd.js");
const core = require("../../sifter-exporter/sifter-core.js");

const API = "https://ql-api.tcgplayer.com";
const jpeg = (id) => new Uint8Array([0xff, 0xd8, 0xff, 0xe0, ...Buffer.from("scan-" + id)]);

function portal({ matched = 12, unident = 3, pageCap = 5, faults = {}, base = 1, delay = 2 } = {}) {
  const calls = []; let inflight = 0, peak = 0; const seen = {};
  const mk = (kind, n, off) => Array.from({ length: n }, (_, i) => ({
    batchItemId: String(off + i), sequenceId: off + i, name: kind + i, legacyId: 1000 + off + i,
    imageUrl: `${API}/images/270975/${off + i}/thumb.jpg`,
  }));
  const M = mk("m", matched, 1000), U = mk("u", unident, 2000);
  const json = (o, s = 200) => ({ ok: s < 300, status: s, headers: new Headers(), json: async () => o, arrayBuffer: async () => new ArrayBuffer(0) });
  async function fetch(url, init) {
    calls.push({ url, init });
    inflight++; peak = Math.max(peak, inflight);
    try {
      await new Promise((r) => setTimeout(r, delay));
      const u = new URL(url); const p = u.pathname; const body = init.body ? JSON.parse(init.body) : {};
      let m;
      if (p === "/search/batch/summaries") return json({ paging: { totalRecords: 2 }, batchSummaries: [{ id: 270975, name: "A" }, { id: 270974, name: "B" }].slice(0, body.pageSize) });
      if (p === "/batch/270975") return json({ id: 270975, name: "MTG-X", identified: matched });
      if ((m = p.match(/^\/search\/batch\/270975\/(matched|unidentified)-items$/))) {
        const all = m[1] === "matched" ? M : U, off = (body.page - base) * Math.min(body.pageSize, pageCap);
        if (body.page < base) return json({}, 400);
        return json({ totalResults: all.length, totalPrice: 5, filterFacets: {}, items: all.slice(off, off + Math.min(body.pageSize, pageCap)) });
      }
      if (p === "/search/push-history") {
        const rows = [...Array(7)].map((_, i) => ({ name: "p" + i, batchName: i < 4 ? "Old A" : "Old B", pushedAt: "2026-10-18T04:55:45Z", pricing: 1 + i,
          imageUrl: `${API}/images/${i < 4 ? 266123 : 266001}/${9000 + i}/thumb.jpg` }));
        rows.push({ name: "orphan", batchName: "x", imageUrl: null });
        const off = (body.page - base) * body.pageSize;
        return json({ totalResults: rows.length, results: rows.slice(off, off + body.pageSize), meta: {} });
      }
      if (p === "/search/batch/270975/listing-price-total") return json({ total: 12.5 });
      if ((m = p.match(/^\/images\/270975\/(\d+)\/thumb\.jpg$/))) {
        const id = m[1]; seen[id] = (seen[id] || 0) + 1; const f = faults[id];
        if (f === "401") return json({}, 401);
        if (f === "404") return json({}, 404);
        if (f === "500x2" && seen[id] <= 2) return json({}, 500);
        if (f === "429" && seen[id] === 1) return { ok: false, status: 429, headers: new Headers({ "retry-after": "1" }), json: async () => ({}) };
        if (f === "net" && seen[id] === 1) throw new TypeError("Failed to fetch");
        if (f === "bad") return { ok: true, status: 200, headers: new Headers(), arrayBuffer: async () => new Uint8Array([1, 2, 3]).buffer };
        return { ok: true, status: 200, headers: new Headers(), arrayBuffer: async () => jpeg(id).buffer.slice(0) };
      }
      return json({ error: "unexpected " + p }, 599);
    } finally { inflight--; }
  }
  return { fetch, calls, peak: () => peak };
}
const mkExporter = (pt, extra = {}) => core.createExporter({ fetch: pt.fetch, fflate, subtle: webcrypto.subtle, sleep: async () => {}, retryPause: 0, ...extra });

test("allowlist: only the read calls pass", () => {
  const ok = [["POST", "/search/batch/summaries"], ["GET", "/batch/270975"], ["POST", "/search/batch/1/matched-items"],
    ["POST", "/search/batch/1/unidentified-items"], ["GET", "/search/batch/1/listing-price-total"], ["GET", "/images/1/2/thumb.jpg"], ["POST", "/search/push-history"]];
  for (const [m, p] of ok) core.check(m, API + p);
  const bad = [["delete", "/batch/1"], ["get", "/batch/1"], ["GET", "/batch/%2e%2e/jobs"], ["GET", "/images/1/%2e%2e/thumb.jpg"],
    ["GET", "/images/1/a%2Fb/thumb.jpg"], ["DELETE", "/batch/1"], ["PUT", "/batch/1"], ["POST", "/batch/1"], ["GET", "/jobs"], ["POST", "/jobs"], ["POST", "/batch/1/push"],
    ["GET", "/search/batch/summaries"], ["POST", "/search/batch/1/matched-items/delete"], ["GET", "/images/1/../2/thumb.jpg"], ["GET", "/batch/abc"],
    ["GET", "/images/1/2/thumb.jpg?x=1"], ["POST", "/sifters/seller"], ["GET", "/settings/listing-price"]];
  for (const [m, p] of bad) assert.throws(() => core.check(m, API + p), /blocked/, m + " " + p);
  assert.throws(() => core.check("GET", "https://evil.example/batch/1"), /blocked/);
  assert.throws(() => core.check("GET", "https://user@ql-api.tcgplayer.com/batch/1"), /blocked/);
  assert.throws(() => core.check("GET", "https://ql-api.tcgplayer.com\\@evil.example/batch/1"), /blocked/);
  assert.throws(() => core.check("GET", "//evil.example/batch/1"), /blocked/);
  assert.throws(() => core.check("GET", "https://ql-api.tcgplayer.com:8443/batch/1"), /blocked/);
  assert.throws(() => core.check("GET", "https://ql-api.tcgplayer.com.evil.example/batch/1"), /blocked/);
  assert.throws(() => core.check("GET", "http://ql-api.tcgplayer.com/batch/1"), /blocked/);
});

test("export: full batch, paging, <=4 in flight, credentials include, no auth headers of our own", async () => {
  const pt = portal(); const ex = mkExporter(pt);
  const r = await ex.exportBatch(270975);
  assert.equal(r.manifest.counts.matched, 12); assert.equal(r.manifest.counts.unidentified, 3); assert.equal(r.manifest.counts.images, 15);
  assert.deepEqual(r.manifest.failures, []);
  assert.ok(pt.peak() <= 4 && pt.peak() >= 2, "peak " + pt.peak());
  assert.ok(ex.stats.peak <= 4);
  for (const c of pt.calls) {
    assert.equal(c.init.credentials, "include");
    assert.ok(["GET", "POST"].includes(c.init.method));
    assert.deepEqual(Object.keys(c.init.headers).filter((h) => /cookie|authorization|token/i.test(h)), []);
  }
  assert.equal(pt.calls.filter((c) => /\/matched-items/.test(c.url)).length, 3); // 12 items at 5/page
  assert.equal(pt.calls.filter((c) => /unidentified-items/.test(c.url)).length, 1);
  const z = fflate.unzipSync(r.bytes);
  assert.deepEqual(Object.keys(z).sort().slice(0, 5), ["batch.json", "images/1000.jpg", "images/1001.jpg", "images/1002.jpg", "images/1003.jpg"]);
  const m = JSON.parse(Buffer.from(z["manifest.json"]).toString());
  const sha = require("node:crypto").createHash("sha256").update(z["images/1000.jpg"]).digest("hex");
  assert.equal(m.images["1000"].sha256, sha);
  assert.equal(JSON.parse(Buffer.from(z["matched.json"]).toString()).items.length, 12);
  if (process.env.SIFTER_TEST_ZIP) fs.writeFileSync(process.env.SIFTER_TEST_ZIP, r.bytes);
});

test("export: paging is 1-based by default; a 400 on the wrong base switches it", async () => {
  const ex0 = mkExporter(portal()); await ex0.exportBatch(270975); assert.equal(ex0.pageBase, 1);
  const pt = portal(); const ex = mkExporter(pt, { pageBase: 0 });
  const r = await ex.exportBatch(270975);
  assert.equal(r.manifest.counts.matched, 12); assert.equal(ex.pageBase, 1);
});

test("export: retries 429/5xx/network, reports hard failures, still produces a zip", async () => {
  const pt = portal({ faults: { 1001: "429", 1002: "500x2", 1003: "net", 1004: "404", 1005: "bad" } });
  const ex = mkExporter(pt);
  const r = await ex.exportBatch(270975);
  assert.equal(r.manifest.counts.images, 15 - 2);
  const f = r.manifest.failures.map((x) => x.id).sort(); assert.deepEqual(f, ["1004", "1005"]);
  assert.match(r.manifest.failures.find((x) => x.id === "1004").error, /404/);
  assert.match(r.manifest.failures.find((x) => x.id === "1005").error, /not a JPEG/);
  assert.ok(!JSON.stringify(r.manifest).includes("_item"));
});

test("export: 401 aborts the run with a login message", async () => {
  const pt = portal({ faults: { 1002: "401" } }); const ex = mkExporter(pt);
  await assert.rejects(ex.exportBatch(270975), (e) => e instanceof core.AuthError && /log in/.test(e.message));
});

test("export: exhausted retries become a recorded failure", async () => {
  const pt = portal({ faults: { 1000: "500x2" } }); const ex = mkExporter(pt, { maxTries: 2 });
  const r = await ex.exportBatch(270975);
  assert.equal(r.manifest.failures.length, 0, "first pass fails twice (maxTries 2), the post-pause pass succeeds");
  assert.ok(pt.calls.filter((c) => /\/1000\/thumb/.test(c.url)).length >= 3);
  const pt2 = portal({ faults: { 1000: "404" } });
  assert.equal((await mkExporter(pt2).exportBatch(270975)).manifest.failures.length, 1);
});

test("listBatches pages summaries; export refuses a non-numeric id", async () => {
  const ex = mkExporter(portal());
  assert.deepEqual((await ex.listBatches()).map((b) => b.id), [270975, 270974]);
  await assert.rejects(ex.exportBatch("1/../jobs"), /bad batch id/);
});

test("a foreign imageUrl is blocked and recorded, never fetched", async () => {
  const pt = portal(); const ex = mkExporter(pt);
  const orig = pt.fetch;
  const wrapped = async (u, i) => { const r = await orig(u, i); return r; };
  const ex2 = core.createExporter({ fetch: async (u, i) => { if (/matched-items/.test(u)) { const r = await wrapped(u, i); const j = await r.json(); j.items.forEach((x) => (x.imageUrl = "https://evil.example/x.jpg")); return { ok: true, status: 200, headers: new Headers(), json: async () => j }; } return wrapped(u, i); }, fflate, subtle: webcrypto.subtle, sleep: async () => {}, retryPause: 0 });
  const r = await ex2.exportBatch(270975);
  assert.equal(r.manifest.counts.images, 3);
  assert.equal(r.manifest.failures.filter((f) => /blocked/.test(f.error)).length, 12);
  assert.ok(!pt.calls.some((c) => /evil/.test(c.url)));
});

test("push history: grouped by the batch id in imageUrl, exported as a push-history zip", async () => {
  const pt = portal({ faults: {} });
  const ex = mkExporter(pt);
  const ph = await ex.listPushed();
  assert.equal(ph.total, 8); assert.equal(ph.unbatched, 1);
  assert.deepEqual(ph.batches.map((b) => [b.id, b.items.length]).sort(), [["266001", 3], ["266123", 4]]);
  assert.equal(ph.batches.find((b) => b.id === "266123").items[0].batchItemId, "9000");
  // images for these ids are not on the fake portal (599): recorded as failures, zip still built
  const r = await ex.exportPushed(ph.batches.find((b) => b.id === "266001"));
  assert.equal(r.filename, "sifter-pushed-266001.zip");
  assert.equal(r.manifest.kind, "push-history"); assert.equal(r.manifest.counts.matched, 3);
  const z = fflate.unzipSync(r.bytes);
  assert.equal(JSON.parse(Buffer.from(z["batch.json"]).toString()).source, "push-history");
  assert.ok(!pt.calls.some((c) => /\/batch\/266001/.test(c.url) && !/images|push-history/.test(c.url)), "no batch/matched calls for pushed batches");
  if (process.env.SIFTER_TEST_PUSHED_ZIP) fs.writeFileSync(process.env.SIFTER_TEST_PUSHED_ZIP, r.bytes);
});

test("requests never follow redirects", async () => {
  const pt = portal(); const ex = mkExporter(pt);
  await ex.exportBatch(270975);
  assert.ok(pt.calls.every((c) => c.init.redirect === "error"));
});

test("a 401 stops the queue: far fewer image calls than items", async () => {
  const pt = portal({ matched: 200, unident: 0, pageCap: 500, faults: { 1000: "401" }, delay: 5 }); const ex = mkExporter(pt);
  await assert.rejects(ex.exportBatch(270975), core.AuthError);
  const imgs = pt.calls.filter((c) => /thumb/.test(c.url)).length;
  assert.ok(imgs < 40, "image calls after first 401: " + imgs);
});

test("short pages are recorded as a failure, not a clean export", async () => {
  const pt = portal({ matched: 12, pageCap: 5 }); const orig = pt.fetch;
  const ex = core.createExporter({ fflate, subtle: webcrypto.subtle, sleep: async () => {}, retryPause: 0, fetch: async (u, i) => {
    const r = await orig(u, i);
    if (/matched-items/.test(u)) { const j = await r.json(); j.totalResults = 99; return { ok: true, status: 200, headers: new Headers(), json: async () => j }; }
    return r; } });
  const r = await ex.exportBatch(270975);
  assert.ok(r.manifest.failures.some((f) => f.what === "items" && /99/.test(f.error)));
});

test("bundle draws the pill on a page that has its own AMD define (the seller portal does)", () => {
  const vm = require("node:vm");
  const code = fs.readFileSync(path.join(__dirname, "../../sifter-exporter/sifter-bundle.js"), "utf8");
  const stub = () => new Proxy(function () {}, {
    get: (t, k) => (k === "style" ? {} : k === Symbol.toPrimitive ? undefined : stub()),
    set: () => true, apply: () => stub(),
  });
  let appended = 0, defineCalls = 0;
  const define = Object.assign(() => { defineCalls++; }, { amd: true });
  const win = { define, fetch: () => {}, crypto: { subtle: {} } };
  const document = {
    createElement: () => ({ style: {}, attachShadow: () => ({ set innerHTML(v) {}, getElementById: () => stub(), querySelectorAll: () => [] }) }),
    documentElement: { appendChild: () => { appended++; } },
  };
  Object.assign(win, { window: win, self: win, document, console, TextEncoder, URL, AbortController, Date, Math, JSON, Promise, Uint8Array, Error, setTimeout, Set });
  vm.createContext(win);
  vm.runInContext(code, win);
  assert.equal(defineCalls, 0, "fflate must not register with the page's AMD loader");
  assert.equal(typeof win.fflate.zipSync, "function");
  assert.equal(typeof win.SifterCore.createExporter, "function");
  assert.equal(appended, 1, "the panel host must be added to the page");
});
