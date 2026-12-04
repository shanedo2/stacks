"""Stacks accounts: who may come in, and the invitations that let them.

There are no passwords here. Someone else has already checked who the caller is before a request arrives:
Cloudflare Access (an emailed one-time code; it hands us a signed token) or Tailscale (the tailnet knows the
account). This module only keeps the list of accounts that are welcome, and single-use invitations that let a
new account add itself under a name.

Store: <sifter dir>/people.sqlite. An invitation is a random token; only its SHA-256 is kept.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
from typing import Any, Callable

INVITE_DAYS = 14
TEAM_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_lock = threading.Lock()
_certs: dict[str, Any] = {"team": None, "at": 0.0, "keys": []}
_certs_lock = threading.Lock()


class Refused(Exception):
    """The request cannot be done; the message is safe to show."""


def db_path(root: str) -> str:
    return os.path.join(root, "people.sqlite")


def _con(root: str) -> sqlite3.Connection:
    os.makedirs(root, exist_ok=True)
    con = sqlite3.connect(db_path(root), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS people (login TEXT PRIMARY KEY, name TEXT NOT NULL, admin INTEGER NOT NULL DEFAULT 0, "
                "can_add INTEGER NOT NULL DEFAULT 1, added REAL, via TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS invites (hash TEXT PRIMARY KEY, name TEXT, can_add INTEGER NOT NULL DEFAULT 1, created REAL, "
                "expires REAL, by TEXT, used_at REAL, used_by TEXT, revoked INTEGER NOT NULL DEFAULT 0)")
    # card requests live here, beside the accounts, because each one names two accounts by login
    con.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, from_login TEXT NOT NULL, to_login TEXT NOT NULL, stack TEXT NOT NULL, "
                "name TEXT, set_name TEXT, number TEXT, printing TEXT, qty INTEGER NOT NULL, note TEXT, status TEXT NOT NULL, created REAL, updated REAL)")
    return con


def _norm(login: Any) -> str:
    return str(login or "").strip().lower()[:254]


def state(root: str) -> str:
    """off: no accounts yet (everyone who can reach the page shares it). on: only listed accounts get in.
    broken: the list is there but cannot be read, so nobody gets in."""
    if not os.path.exists(db_path(root)):
        return "off"
    try:
        con = _con(root)
        try:
            return "on" if con.execute("SELECT 1 FROM people LIMIT 1").fetchone() else "off"
        finally:
            con.close()
    except sqlite3.Error:
        return "broken"  # there, but unreadable: that must never turn into "everyone is the admin"


def get(root: str, login: str) -> dict | None:
    login = _norm(login)
    if not login or not os.path.exists(db_path(root)):
        return None
    try:
        con = _con(root)
        try:
            r = con.execute("SELECT * FROM people WHERE login=?", (login,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return {"login": r["login"], "name": r["name"], "admin": bool(r["admin"]), "canAdd": bool(r["can_add"])} if r else None


def everyone(root: str) -> list[dict]:
    if not os.path.exists(db_path(root)):
        return []
    con = _con(root)
    try:
        return [{"login": r["login"], "name": r["name"], "admin": bool(r["admin"]), "canAdd": bool(r["can_add"]), "added": r["added"],
                 "via": r["via"]} for r in con.execute("SELECT * FROM people ORDER BY lower(name)")]
    finally:
        con.close()


def fold(name: Any) -> str:
    """How two display names are told apart, everywhere: as the card log does it."""
    return str(name or "").strip().lower()


def add(root: str, login: str, name: str, admin: bool = False, can_add: bool = True, via: str = "admin") -> dict:
    login = _norm(login)
    if not login or not name:
        raise Refused("an account and a name are both needed")
    with _lock:
        con = _con(root)
        try:
            if any(fold(r["name"]) == fold(name) and r["login"] != login for r in con.execute("SELECT login, name FROM people")):
                raise Refused("someone here already uses that name; pick another")
            con.execute("INSERT INTO people (login, name, admin, can_add, added, via) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(login) DO UPDATE SET name=excluded.name, admin=max(admin, excluded.admin), can_add=excluded.can_add",
                        (login, name, int(admin), int(can_add), time.time(), via))
            con.commit()
        finally:
            con.close()
    return get(root, login)  # type: ignore[return-value]


def found(root: str, login: str, name: str) -> dict:
    """Turn accounts on: the first account, who runs it. Only ever succeeds once, however many ask at once."""
    login = _norm(login)
    if not login or not name:
        raise Refused("an account and a name are both needed")
    with _lock:
        con = _con(root)
        try:
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT 1 FROM people LIMIT 1").fetchone():
                raise Refused("accounts are already on")
            con.execute("INSERT INTO people (login, name, admin, can_add, added, via) VALUES (?,?,1,1,?,?)", (login, name, time.time(), "founder"))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
    return get(root, login)  # type: ignore[return-value]


def remove(root: str, login: str) -> None:
    """Take an account off the list. Their cards stay. The last admin cannot be removed: that would lock the door
    with nobody holding the key."""
    login = _norm(login)
    with _lock:
        con = _con(root)
        try:
            con.execute("BEGIN IMMEDIATE")  # the tailnet copy and the public copy share this file: count and delete as one step
            row = con.execute("SELECT admin FROM people WHERE login=?", (login,)).fetchone()
            if not row:
                raise Refused("no such account")
            if row["admin"] and con.execute("SELECT count(*) FROM people WHERE admin=1").fetchone()[0] <= 1:
                raise Refused("that is the only person who runs Stacks; make someone else an admin first")
            con.execute("DELETE FROM people WHERE login=?", (login,))
            # their requests go with them, asked and received: the name may later belong to a different account
            con.execute("DELETE FROM requests WHERE from_login=? OR to_login=?", (login, login))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()


def set_admin(root: str, login: str, on: bool) -> None:
    """Let someone else run Stacks too, or take that back. There is always at least one."""
    login = _norm(login)
    with _lock:
        con = _con(root)
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT admin FROM people WHERE login=?", (login,)).fetchone()
            if not row:
                raise Refused("no such account")
            if not on and row["admin"] and con.execute("SELECT count(*) FROM people WHERE admin=1").fetchone()[0] <= 1:
                raise Refused("that is the only person who runs Stacks; make someone else an admin first")
            con.execute("UPDATE people SET admin=?, can_add=max(can_add, ?) WHERE login=?", (int(on), int(on), login))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_invite(root: str, by: str, name: str | None, can_add: bool = True, days: int = INVITE_DAYS) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        con = _con(root)
        try:
            con.execute("DELETE FROM invites WHERE expires < ? AND used_at IS NULL", (now - 30 * 86400,))
            if con.execute("SELECT count(*) FROM invites WHERE used_at IS NULL AND revoked=0 AND expires>?", (now,)).fetchone()[0] >= 50:
                raise Refused("there are already 50 open invitations; cancel some first")
            con.execute("INSERT INTO invites (hash, name, can_add, created, expires, by) VALUES (?,?,?,?,?,?)",
                        (_hash(token), name, int(can_add), now, now + days * 86400, _norm(by)))
            con.commit()
        finally:
            con.close()
    return token


def invites(root: str) -> list[dict]:
    """Open and recent invitations, newest first. Never the token: only a short id made from its hash."""
    if not os.path.exists(db_path(root)):
        return []
    now = time.time()
    con = _con(root)
    try:
        return [{"id": r["hash"][:16], "name": r["name"], "canAdd": bool(r["can_add"]), "created": r["created"], "expires": r["expires"],
                 "usedBy": r["used_by"], "state": "used" if r["used_at"] else "cancelled" if r["revoked"] else "expired" if r["expires"] <= now else "open"}
                for r in con.execute("SELECT * FROM invites ORDER BY created DESC LIMIT 100")]
    finally:
        con.close()


def revoke_invite(root: str, short: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{16}", short or ""):
        raise Refused("no such invitation")
    with _lock:
        con = _con(root)
        try:
            if not con.execute("UPDATE invites SET revoked=1 WHERE substr(hash,1,16)=? AND used_at IS NULL AND revoked=0", (short,)).rowcount:
                raise Refused("no such open invitation")
            con.commit()
        finally:
            con.close()


def peek(root: str, token: str) -> dict | None:
    """The open invitation behind a token, or None. Says nothing about why a token is no good."""
    if not token or len(token) > 200 or not os.path.exists(db_path(root)):
        return None
    try:
        con = _con(root)
        try:
            r = con.execute("SELECT * FROM invites WHERE hash=?", (_hash(token),)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if not r or r["used_at"] or r["revoked"] or r["expires"] <= time.time():
        return None
    return {"name": r["name"], "canAdd": bool(r["can_add"])}


def redeem(root: str, token: str, login: str, name: str, taken: Callable[[str], bool]) -> dict:
    """Use an invitation once: put this account on the list under a name. `taken(name)` says whether the name
    already belongs to someone else's cards, unless the invitation itself named them."""
    login = _norm(login)
    if not login:
        raise Refused("we could not tell which account you are signed in with")
    with _lock:
        con = _con(root)
        try:
            con.execute("BEGIN IMMEDIATE")
            r = con.execute("SELECT * FROM invites WHERE hash=?", (_hash(token or ""),)).fetchone()
            if not r or r["used_at"] or r["revoked"] or r["expires"] <= time.time():
                raise Refused("this invitation is no longer good; ask for a new one")
            if con.execute("SELECT 1 FROM people WHERE login=?", (login,)).fetchone():
                raise Refused("you are already in")
            name = r["name"] or name
            if not name:
                raise Refused("pick a name")
            # compared the way the card log compares names (Python's lower()): SQLite's lower() folds a-z only,
            # so "Éric" and "éric" were two people here and one person there
            clash = any(fold(r2["name"]) == fold(name) for r2 in con.execute("SELECT name FROM people"))
            if clash or (not r["name"] and taken(name)):
                raise Refused("someone here already uses that name; pick another")
            con.execute("INSERT INTO people (login, name, admin, can_add, added, via) VALUES (?,?,?,?,?,?)",
                        (login, name, 0, r["can_add"], time.time(), "invite"))
            con.execute("UPDATE invites SET used_at=?, used_by=? WHERE hash=?", (time.time(), login, r["hash"]))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
    return get(root, login)  # type: ignore[return-value]


# ---------------------------------------------------------------- requests ---
# One person asks another for a card the other has. Both ends are accounts (logins), set by the server from who is
# signed in; what goes out to the page is display names only. States:
#   open -> accepted | declined | done   (the person asked)        open | accepted -> cancelled   (the person asking)
#   accepted -> done | declined          (the person asked)        declined, done, cancelled are final

REQ_LIVE = ("open", "accepted")
REQ_MOVES = {  # new status: (which end may set it, the statuses it may be set from)
    "cancelled": ("from_login", ("open", "accepted")),
    "accepted": ("to_login", ("open",)),
    "declined": ("to_login", ("open", "accepted")),
    "done": ("to_login", ("open", "accepted")),
}
REQ_MAX_DAY = 200      # requests one account may create in a rolling day, whatever became of them
REQ_MAX_LIVE = 40      # live requests one account may have out at once
REQ_NOTE = 200
REQ_KEEP_DAYS = 180    # finished requests are dropped after this long


def clean_note(v: Any) -> str:
    """A short one-line note: control characters dropped, runs of blanks collapsed, cut at REQ_NOTE."""
    s = "".join(ch if ch.isprintable() else " " for ch in str(v or ""))
    return " ".join(s.split())[:REQ_NOTE]


def login_for_name(root: str, name: str) -> str | None:
    """The one account that goes by this display name (any case), else None: no account, or more than one."""
    if not name or not os.path.exists(db_path(root)):
        return None
    con = _con(root)
    try:
        rows = [r for r in con.execute("SELECT login, name FROM people") if fold(r["name"]) == fold(name)][:2]
    finally:
        con.close()
    return rows[0]["login"] if len(rows) == 1 else None


def other_names(root: str, login: str) -> list[str]:
    """Display names of every account but this one: who can be asked."""
    return [p["name"] for p in everyone(root) if p["login"] != _norm(login)]


def _req_out(r: sqlite3.Row, me: str) -> dict:
    # an explicit list of what leaves: names, never the two logins the row is keyed on
    return {"id": r["id"], "stack": r["stack"], "name": r["name"], "setName": r["set_name"], "cardNumber": r["number"],
            "printing": r["printing"], "qty": r["qty"], "note": r["note"] or "", "status": r["status"], "created": r["created"],
            "updated": r["updated"], "from": r["from_name"], "to": r["to_name"],
            "role": "asker" if r["from_login"] == me else "owner" if r["to_login"] == me else "other"}


_REQ_SELECT = ("SELECT q.*, f.name AS from_name, t.name AS to_name FROM requests q "
               "JOIN people f ON f.login=q.from_login JOIN people t ON t.login=q.to_login ")


def new_request(root: str, from_login: str, to_login: str, card: dict, qty: int, note: Any = "") -> dict:
    """`from_login` asks `to_login` for `qty` of one printing. `card` is {stack, name, setName, cardNumber, printing},
    kept as a snapshot: a stack key can change when a batch is imported again."""
    a, b = _norm(from_login), _norm(to_login)
    if not a or not b:
        raise Refused("requests need accounts at both ends")
    if a == b:
        raise Refused("those are your own cards")
    now = time.time()
    rid = secrets.token_hex(8)
    with _lock:
        con = _con(root)
        try:
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT count(*) FROM people WHERE login IN (?,?)", (a, b)).fetchone()[0] != 2:
                raise Refused("requests need accounts at both ends")
            con.execute("DELETE FROM requests WHERE status NOT IN ('open','accepted') AND updated < ?", (now - REQ_KEEP_DAYS * 86400,))
            if con.execute("SELECT 1 FROM requests WHERE from_login=? AND to_login=? AND stack=? AND status IN ('open','accepted')",
                           (a, b, card["stack"])).fetchone():
                raise Refused("you have already asked them for this card")
            if con.execute("SELECT count(*) FROM requests WHERE from_login=? AND status IN ('open','accepted')", (a,)).fetchone()[0] >= REQ_MAX_LIVE:
                raise Refused(f"you already have {REQ_MAX_LIVE} requests waiting; cancel some first")
            if con.execute("SELECT count(*) FROM requests WHERE from_login=? AND created > ?", (a, now - 86400)).fetchone()[0] >= REQ_MAX_DAY:
                raise Refused(f"that is {REQ_MAX_DAY} requests in a day; try again tomorrow")
            con.execute("INSERT INTO requests (id, from_login, to_login, stack, name, set_name, number, printing, qty, note, status, created, updated) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,'open',?,?)",
                        (rid, a, b, card["stack"], *(None if card.get(k) is None else str(card[k])[:200] for k in ("name", "setName", "cardNumber", "printing")),
                         int(qty), clean_note(note), now, now))
            r = con.execute(_REQ_SELECT + "WHERE q.id=?", (rid,)).fetchone()
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
    return _req_out(r, a)


def requests_of(root: str, login: str, everything: bool = False) -> list[dict]:
    """The requests this account made or received, newest first; with `everything`, everyone's (for whoever runs it)."""
    me = _norm(login)
    if not me or not os.path.exists(db_path(root)):
        return []
    con = _con(root)
    try:
        if everything:
            rows = con.execute(_REQ_SELECT + "ORDER BY q.created DESC LIMIT 200").fetchall()
        else:
            rows = con.execute(_REQ_SELECT + "WHERE q.from_login=? OR q.to_login=? ORDER BY q.created DESC LIMIT 200", (me, me)).fetchall()
    finally:
        con.close()
    return [_req_out(r, me) for r in rows]


def move_request(root: str, rid: str, login: str, status: str) -> dict:
    """Change a request's status as `login`. Only the right end of the request may make each change; to anyone
    else (and for a change that is no longer possible) the request simply is not there."""
    me = _norm(login)
    if status not in REQ_MOVES or not me or not re.fullmatch(r"[0-9a-f]{16}", rid or ""):
        raise Refused("no such request")
    col, was = REQ_MOVES[status]
    with _lock:
        con = _con(root)
        try:
            con.execute("BEGIN IMMEDIATE")  # three copies share this file: check and change as one step
            n = con.execute(f"UPDATE requests SET status=?, updated=? WHERE id=? AND {col}=? AND status IN ({','.join('?' * len(was))})",
                            (status, time.time(), rid, me, *was)).rowcount
            if not n:
                raise Refused("no such request")
            r = con.execute(_REQ_SELECT + "WHERE q.id=?", (rid,)).fetchone()
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
    return _req_out(r, me)


# ------------------------------------------------------ Cloudflare Access ---

def access_config() -> tuple[str, str] | None:
    """(team, audience tag) when Cloudflare Access is set up for this copy, else None."""
    team, aud = os.environ.get("OVERLORD_CF_TEAM", "").strip().lower(), os.environ.get("OVERLORD_CF_AUD", "").strip()
    if not team and not aud:
        # OVERLORD_PUBLIC=1 says "this copy sits behind the public door" even if its two settings went missing
        return BAD if os.environ.get("OVERLORD_PUBLIC") == "1" else None
    if TEAM_RE.fullmatch(team) and re.fullmatch(r"[0-9a-f]{32,128}", aud):
        return team, aud
    return BAD  # someone meant this to be the public copy and mistyped: it stays a public copy, and lets nobody in


BAD = ("", "")  # truthy on purpose: every "is this the public copy?" check still says yes


# --------------------------------------------------- the tailnet guest door ---

def tailnet_door() -> bool:
    """OVERLORD_TAILNET_DOOR=1: this copy sits on a unix socket behind `tailscale serve` on a Tailscale machine
    of its own that is shared with friends. Like the public copy it is Stacks and nothing else, and it never
    runs as "everyone shares it". Who a visitor is comes from the login `tailscale serve` writes on the request."""
    return os.environ.get("OVERLORD_TAILNET_DOOR") == "1"


def guest_door() -> str | None:
    """Which door friends come in by on this copy: "cloudflare", "tailscale", "broken" (both were asked for: nobody
    gets in), or None for the home copy on the tailnet."""
    cf, ts = access_config(), tailnet_door()
    if cf and ts:
        return "broken"
    return "cloudflare" if cf else "tailscale" if ts else None


def _b64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def fetch_certs(team: str) -> list[dict]:
    with urllib.request.urlopen(urllib.request.Request(f"https://{team}.cloudflareaccess.com/cdn-cgi/access/certs",
                                                        headers={"User-Agent": "stacks/0.3", "Accept": "application/json"}), timeout=8) as r:
        doc = json.loads(r.read(1 << 20))
    return [k for k in doc.get("keys", []) if isinstance(k, dict)]


def certs(team: str, kid: str, fetch: Callable[[str], list[dict]] | None = None) -> list[dict]:
    """Cloudflare's signing keys, kept for an hour; fetched again (at most once a minute) when a new key id shows up."""
    def current() -> list[dict] | None:
        now = time.time()
        known = _certs["team"] == team and any(k.get("kid") == kid for k in _certs["keys"])
        if (known and now - _certs["at"] < 3600) or (not known and _certs["team"] == team and now - _certs["at"] < 60):
            return _certs["keys"]
        return None

    keys = current()
    if keys is not None:
        return keys
    with _certs_lock:  # one fetch at a time: a burst of odd tokens waits for it instead of each starting its own
        keys = current()
        if keys is not None:
            return keys
        old = _certs["keys"] if _certs["team"] == team else []
        _certs.update(team=team, at=time.time(), keys=old)  # stamped before asking, so a slow answer is not asked for again
        try:
            keys = (fetch or fetch_certs)(team)
        except Exception:  # noqa: BLE001: no keys means nobody is recognised, which is the safe way to fail
            keys = old
        _certs.update(team=team, at=time.time(), keys=keys)
        return keys


_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def verify_access(token: str, team: str, aud: str, keys: list[dict], now: float | None = None) -> str | None:
    """The email inside a Cloudflare Access token, if the token is genuine, for us, and in date. Else None.

    RS256 only, checked with the public key (nothing secret is involved): signature, audience, issuer, expiry."""
    try:
        h64, p64, s64 = token.split(".")
        head, body = json.loads(_b64(h64)), json.loads(_b64(p64))
        if head.get("alg") != "RS256":
            return None
        key = next((k for k in keys if k.get("kid") == head.get("kid") and k.get("kty") == "RSA"), None)
        if key is None:
            return None
        n, e = int.from_bytes(_b64(key["n"]), "big"), int.from_bytes(_b64(key["e"]), "big")
        sig, klen = int.from_bytes(_b64(s64), "big"), (n.bit_length() + 7) // 8
        if n.bit_length() < 2040 or e < 3 or sig >= n:
            return None
        want = b"\x00\x01" + b"\xff" * (klen - len(_SHA256_PREFIX) - 32 - 3) + b"\x00" + _SHA256_PREFIX + hashlib.sha256(f"{h64}.{p64}".encode()).digest()
        if not hmac.compare_digest(pow(sig, e, n).to_bytes(klen, "big"), want):
            return None
        auds = body.get("aud")
        t = time.time() if now is None else now
        if aud not in (auds if isinstance(auds, list) else [auds]) or body.get("iss") != f"https://{team}.cloudflareaccess.com":
            return None
        if not (isinstance(body.get("exp"), (int, float)) and body["exp"] > t and body.get("nbf", 0) <= t + 60):
            return None
        email = body.get("email")
        return _norm(email) if isinstance(email, str) and "@" in email else None
    except Exception:  # noqa: BLE001: anything odd about a token means "not recognised"
        return None


def access_login(header: str | None) -> str | None:
    cfg = access_config()
    if not cfg or cfg == BAD or not header or len(header) > 8192:
        return None
    try:
        kid = json.loads(_b64(header.split(".")[0])).get("kid", "")
    except Exception:  # noqa: BLE001
        return None
    return verify_access(header, cfg[0], cfg[1], certs(cfg[0], str(kid)))
