# Sifter scan-log exporter (v1.0.0)

Read-only export of Roca Sifter batches from sellerportal.tcgplayer.com: one zip per batch with the batch data and every scan photo, for the viewer at `/sifter`.

**Install (Mac, Chrome, once):** download `sifter-exporter.zip` from the viewer's page, unzip it, open `chrome://extensions`, turn on Developer mode, **Load unpacked**, pick the `sifter-exporter` folder. Open the seller portal while logged in: a **Sifter export** pill appears bottom-right.
**No install:** open DevTools console on the portal tab and paste `fflate-0.8.2.umd.js`, then `sifter-core.js`, then `sifter-export.js` (Chrome asks you to type `allow pasting` first).

- Runs in the page (`world: MAIN`), so requests carry your own login. This code never reads `document.cookie`, never sets an auth header, never logs or stores a token.
- Allowlist (`ALLOW` in `sifter-core.js`, enforced before every request, host must be `ql-api.tcgplayer.com`): `POST /search/batch/summaries`, `POST /search/push-history`, `GET /batch/{id}`, `POST /search/batch/{id}/(matched|unidentified)-items`, `GET /search/batch/{id}/listing-price-total`, `GET /images/{batch}/{item}/thumb.jpg`. Nothing else can be sent.
- At most 4 requests in flight; 429/5xx/network errors retry with backoff (honours `Retry-After`); failed images get a second pass; whatever still fails is listed in `manifest.json` and on screen.
- Vendored `fflate-0.8.2.umd.js`, sha256 `c3b34f2e9f5e74d4d7d64e01cac7a0c01954c6c406414d42185c7b53d6875ddf` (npm `fflate@0.8.2`, MIT, `fflate-LICENSE.txt`). Nothing loads from a CDN.
- Zip: `manifest.json` (counts, failures, sha256 + size of each image), `batch.json`, `matched.json`, `unidentified.json` (`{items, itemsKey, meta}`), `listing-price-total.json`, `images/{batchItemId}.jpg`.

Tests: `node --test tests/js/exporter.test.js` and `.venv/bin/pytest` (the Node-built zip is round-tripped through the Python importer).
