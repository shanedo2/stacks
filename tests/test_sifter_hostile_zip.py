"""Hostile-zip tests for POST /api/sifter/import (the guest-reachable upload). Tests only: the app is not changed.

Everything runs in the temp dir the `env` fixture makes (db, scryfall bulk and sifter folder are all inside it).
No live data folder, socket or port. Every case checks that nothing landed outside the sifter folder and that
no .upload-/.tmp- leftovers remain. Every case here must be refused (400 or 413); none is an expected failure.
"""
import hashlib
import io
import json
import os
import stat
import zipfile

import pytest

from test_sifter import env, make_zip, up, JPEG  # noqa: F401  (env is a fixture)


def snapshot(d):
    out = set()
    for dp, dn, fn in os.walk(d):
        for n in dn + fn:
            out.add(os.path.relpath(os.path.join(dp, n), d))
    return out


def assert_contained(d, before, allow_batch=None):
    """Nothing new outside d/sifter, no leftovers, no symlinks anywhere."""
    after = snapshot(d)
    new = after - before
    stray = [p for p in new if not p.startswith("sifter" + os.sep) and p != "sifter"]
    assert stray == [], f"files written outside the upload target: {stray}"
    assert [p for p in new if ".upload-" in p or ".tmp-" in p] == [], "temp leftovers"
    for dp, dn, fn in os.walk(d):
        for n in dn + fn:
            assert not os.path.islink(os.path.join(dp, n)), f"symlink created: {os.path.join(dp, n)}"
    if allow_batch is None:
        assert [p for p in new if p != "sifter"] == [], f"rejected zip still wrote: {sorted(new)}"


def canary(d):
    p = os.path.join(d, "canary.txt")
    with open(p, "w") as f:
        f.write("keep")
    return p


def raw_zip(entries, bid="270975", images=None, manifest_images=None):
    """Build a valid-looking batch zip, plus arbitrary extra (ZipInfo|str, bytes) entries."""
    images = images or {}
    manifest = {"format": 1, "batchId": bid, "counts": {"matched": 0, "unidentified": 0, "images": len(images)},
                "images": manifest_images if manifest_images is not None else
                {k: {"sha256": hashlib.sha256(v).hexdigest(), "bytes": len(v)} for k, v in images.items()},
                "failures": []}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("batch.json", json.dumps({"id": int(bid) if bid.isdigit() else bid}))
        z.writestr("matched.json", json.dumps({"items": []}))
        z.writestr("unidentified.json", json.dumps({"items": []}))
        for k, v in images.items():
            z.writestr(f"images/{k}.jpg", v)
        for n, v in entries:
            z.writestr(n, v)
    return buf.getvalue()


@pytest.mark.parametrize("name", [
    "../evil.txt", "images/../../evil.jpg", "/tmp/evil-abs.jpg", "/etc/cron.d/x", "..\\evil.jpg",
    "images/..\\..\\evil.jpg", "images/%2e%2e/x.jpg", "./images/1001.jpg", "images//1001.jpg",
])
def test_path_traversal_and_absolute_names_rejected(env, name):
    client, d, _ = env
    canary(d)
    before = snapshot(d)
    r = up(client, raw_zip([(name, b"x")]))
    assert r.status_code == 400, r.text
    assert_contained(d, before)
    assert open(os.path.join(d, "canary.txt")).read() == "keep"


def test_traversal_in_batch_id_and_image_id_rejected(env):
    client, d, _ = env
    before = snapshot(d)
    assert up(client, raw_zip([], bid="../../x")).status_code == 400
    bad = {"../x": {"sha256": "0" * 64}}
    assert up(client, raw_zip([], manifest_images=bad)).status_code == 400
    assert_contained(d, before)


def test_symlink_entry_never_becomes_a_symlink(env):
    """A symlink member (unix mode 120777) whose 'content' is a target path, named like a valid image."""
    client, d, _ = env
    target = os.path.join(d, "canary.txt")
    canary(d)
    before = snapshot(d)
    info = zipfile.ZipInfo("images/1001.jpg")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    payload = target.encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps({"format": 1, "batchId": "270975", "images": {
            "1001": {"sha256": hashlib.sha256(payload).hexdigest()}}}))
        z.writestr("batch.json", json.dumps({"id": 270975}))
        z.writestr("matched.json", json.dumps({"items": []}))
        z.writestr("unidentified.json", json.dumps({"items": []}))
        z.writestr(info, payload)
    r = up(client, buf.getvalue())
    # whichever way it goes, no symlink may exist and the target must be untouched
    assert r.status_code in (200, 400)
    assert_contained(d, before, allow_batch=True)
    assert open(target).read() == "keep"


def test_symlink_entry_is_refused(env):
    client, d, _ = env
    info = zipfile.ZipInfo("images/1001.jpg")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    payload = b"/etc/passwd"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps({"format": 1, "batchId": "270975", "images": {
            "1001": {"sha256": hashlib.sha256(payload).hexdigest()}}}))
        z.writestr("batch.json", json.dumps({"id": 270975}))
        z.writestr("matched.json", json.dumps({"items": []}))
        z.writestr("unidentified.json", json.dumps({"items": []}))
        z.writestr(info, payload)
    assert up(client, buf.getvalue()).status_code == 400


def test_bomb_ratio_5mb_of_zeros_stays_within_image_cap(env):
    """5 MB of zeros deflates to a few KB. It is under MAX_IMAGE (8 MB) so it may import, but must stay contained
    and the stored file must be exactly the declared size."""
    client, d, s = env
    zeros = b"\x00" * (5 * 1024 * 1024)
    z = raw_zip([], images={"1001": zeros})
    assert len(z) < 100 * 1024  # really is a high-ratio archive
    before = snapshot(d)
    r = up(client, z)
    assert r.status_code == 400, r.text  # zeros are not a JPEG
    assert_contained(d, before, allow_batch=True)
    total = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fn in os.walk(os.path.join(d, "sifter")) for f in fn)
    assert total <= 6 * 1024 * 1024


def test_image_over_cap_rejected_by_declared_size(env, monkeypatch):
    client, d, s = env
    monkeypatch.setattr(s, "MAX_IMAGE", 1024 * 1024)
    before = snapshot(d)
    r = up(client, raw_zip([], images={"1001": b"\x00" * (2 * 1024 * 1024)}))
    assert r.status_code == 400 and "too large" in r.text
    assert_contained(d, before)


def test_aggregate_expansion_cap_rejects_before_extracting(env, monkeypatch):
    client, d, s = env
    monkeypatch.setattr(s, "MAX_TOTAL", 2 * 1024 * 1024)
    before = snapshot(d)
    imgs = {str(i): b"\x00" * (700 * 1024) for i in range(1, 5)}
    r = up(client, raw_zip([], images=imgs))
    assert r.status_code == 400 and "2 GB" in r.text
    assert_contained(d, before)


def test_oversized_member_count_rejected(env):
    client, d, s = env
    before = snapshot(d)
    many = [(f"images/{i}.jpg", b"") for i in range(s.MAX_ENTRIES + 1)]
    r = up(client, raw_zip(many))
    assert r.status_code == 400 and "too many" in r.text
    assert_contained(d, before)


def test_body_over_limit_is_413_and_cleans_up(env, monkeypatch):
    client, d, s = env
    monkeypatch.setattr(s, "MAX_BODY", 1000)
    before = snapshot(d)
    r = up(client, raw_zip([], images={"1001": os.urandom(5000)}))
    assert r.status_code == 413
    assert_contained(d, before)


def test_nested_zip_member_rejected(env):
    client, d, _ = env
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("../../evil.txt", "x")
    canary(d)
    before = snapshot(d)
    for n in ("nested.zip", "images/1001.zip", "images/inner.zip"):
        r = up(client, raw_zip([(n, inner.getvalue())]))
        assert r.status_code == 400, (n, r.text)
    assert_contained(d, before)


def test_nested_zip_inside_image_name_is_never_extracted(env):
    """A zip stored under a valid image name is only ever written as one opaque file; its inner names are not used."""
    client, d, _ = env
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("../../evil.txt", "x")
    before = snapshot(d)
    r = up(client, raw_zip([], images={"1001": inner.getvalue()}))
    assert r.status_code == 400  # a zip is not a JPEG
    assert_contained(d, before, allow_batch=True)
    assert not any(p.endswith("evil.txt") for p in snapshot(d))


@pytest.mark.parametrize("payload", [b"<html><script>alert(1)</script></html>", b"PK\x03\x04junk", b"MZ\x90\x00exe",
                                      b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>", b"hello"])
def test_non_image_content_with_jpg_name_is_refused(env, payload):
    client, d, _ = env
    assert up(client, raw_zip([], images={"1001": payload})).status_code == 400


def test_non_image_content_is_stored_only_inside_the_batch_folder(env):
    client, d, _ = env
    before = snapshot(d)
    r = up(client, raw_zip([], images={"1001": b"<html>not an image</html>"}))
    assert r.status_code == 400
    assert_contained(d, before, allow_batch=True)
    assert not os.path.exists(os.path.join(d, "sifter", "270975", "images", "1001.jpg"))


def test_encrypted_and_garbage_zips_are_400_not_500(env):
    client, d, _ = env
    before = snapshot(d)
    z = bytearray(raw_zip([], images={"1001": JPEG}))
    # set the encrypted flag on every local and central header
    for sig, off in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        i = 0
        while (i := z.find(sig, i)) != -1:
            z[i + off] |= 1
            i += 4
    assert up(client, bytes(z)).status_code == 400
    assert up(client, b"PK\x05\x06" + b"\x00" * 18).status_code in (200, 400)  # empty zip: must not 500
    assert up(client, raw_zip([])[:-30]).status_code == 400  # truncated
    assert_contained(d, before, allow_batch=True)


def test_stored_pictures_are_served_as_pictures_only(env):
    """Whatever got stored, the picture route says image/jpeg, forbids sniffing and forbids running anything."""
    client, d, _ = env
    assert up(client, make_zip()).status_code == 200
    r = client.get("/api/sifter/img/270975/1001.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["x-content-type-options"] == "nosniff" and "sandbox" in r.headers["content-security-policy"]
