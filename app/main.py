"""mtg-overlord API. Events go up via POST, come down via SSE (Last-Event-ID = server_seq)."""
from __future__ import annotations

import asyncio
import json
import os
from collections import defaultdict
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.utils import is_body_allowed_for_status_code
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import events as ev_model
from . import judge
from . import sifter
from .db import Store

STATIC = os.path.join(os.path.dirname(__file__), "..", "static")
OWNER = os.environ.get("OVERLORD_OWNER", "")  # Tailscale login allowed to delete games; empty = anyone



class SafeJSON(JSONResponse):
    """The app's JSON reply. Written exactly as the stock one (so every reply that could be sent before is the same
    bytes), except that a character which cannot be sent (a lone surrogate) becomes "?" in that one place instead of
    the whole reply failing. The storage rules keep such text out; this is the net under them (design note 3, E2)."""

    def render(self, content: Any) -> bytes:
        return json.dumps(content, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")).encode("utf-8", "replace")


ERROR_BYTES = 300  # an error reply says what was wrong in a line; it never hands the request back (design note 3, E1)


def _say(v: Any, limit: int = ERROR_BYTES) -> str:
    return sifter._plain_text(str(v)[:2000], limit)


app = FastAPI(title="mtg-overlord", default_response_class=SafeJSON)


@app.exception_handler(StarletteHTTPException)
async def http_error(req: Request, exc: StarletteHTTPException) -> Response:
    headers = getattr(exc, "headers", None)
    if not is_body_allowed_for_status_code(exc.status_code):
        return Response(status_code=exc.status_code, headers=headers)
    return SafeJSON({"detail": _say(exc.detail)}, status_code=exc.status_code, headers=headers)


@app.exception_handler(RequestValidationError)
async def invalid_request(req: Request, exc: RequestValidationError) -> Response:
    """One line naming the first field that was wrong. The stock reply lists every error with the input beside it."""
    try:
        first = (exc.errors() or [{}])[0]
        where = ".".join(_say(x, 40) for x in first.get("loc", ()))
        what = _say(first.get("msg") or "not in the expected form", 160)
    except Exception:  # noqa: BLE001 — an error about an error must still be a short answer
        where, what = "", "not in the expected form"
    return SafeJSON({"detail": _say(f"{where}: {what}" if where else what)}, status_code=422)


store = Store()
app.include_router(judge.router)

MAX_REQUEST_BODY = 64 * 1024  # every request body except a card upload (which has its own limits)
PUBLIC_OK = ("/stacks", "/sifter", "/healthz")
# The only static files a guest copy hands out: exactly what static/sifter.html loads (tests/test_sifter.py checks the
# two stay in step). The game table's script (app.js, reducer.js) and the rest are not served there.
PUBLIC_STATIC = ("/static/sifter.js", "/static/sifter.css", "/static/icon-192.png")


@app.middleware("http")
async def public_copy_serves_stacks_only(req: Request, call_next):
    """A copy friends come in by (behind Cloudflare Access, or on the shared Tailscale machine) is the Stacks page
    and nothing else: the game table, the judge and the rest have no accounts of their own, so on that copy they
    do not exist."""
    p = req.url.path
    if req.method not in ("GET", "HEAD", "OPTIONS") and p != "/api/sifter/import":
        # nothing but a card upload has a body of any size; refuse a large one before any route reads it
        cl = req.headers.get("content-length")
        if cl is None:
            if "chunked" in (req.headers.get("transfer-encoding") or "").lower():
                return JSONResponse({"detail": "send a Content-Length"}, status_code=411)
        elif not (cl.isascii() and cl.isdigit() and len(cl) < 13):
            return JSONResponse({"detail": "bad Content-Length"}, status_code=400)
        elif int(cl) > MAX_REQUEST_BODY:
            return JSONResponse({"detail": "request too large"}, status_code=413)
    door = sifter.PP.guest_door()
    if door and p == "/":
        return RedirectResponse("/stacks", status_code=307)  # the bare address is the one friends will type
    if door and not (p in PUBLIC_OK or p in PUBLIC_STATIC or p.startswith("/api/sifter/")):
        return JSONResponse({"detail": "not found"}, status_code=404)
    return await call_next(req)
_subs: dict[str, set[asyncio.Queue]] = defaultdict(set)


def _login(req: Request) -> str | None:
    return req.headers.get("tailscale-user-login")


def _may_delete(req: Request) -> bool:
    # who is calling is proved, not read from a header anyone on the tailnet could type: sifter.resolve_login believes
    # the header only from this machine (tailscale serve) and otherwise asks tailscaled whose address it is
    return not OWNER or sifter.resolve_login(req) == OWNER


app.include_router(sifter.make_router(lambda req: _may_delete(req)))  # scan log is owner-only when OVERLORD_OWNER is set


class SeatIn(BaseModel):
    name: str
    commander_name: str | None = None
    commander_oracle_id: str | None = None
    partner_name: str | None = None
    partner_oracle_id: str | None = None


class GameIn(BaseModel):
    seats: list[SeatIn] = Field(min_length=1, max_length=8)
    starting_life: int = 40
    client_id: str
    label: str | None = None


class EventIn(BaseModel):
    event_id: str
    client_id: str
    client_seq: int = 0
    actor_seat: int | None = None
    type: str
    payload: dict[str, Any] = {}
    created_at: float | None = None


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/me")
def me(req: Request):
    login = _login(req)
    return {"login": login, "owner": _may_delete(req)}


@app.get("/api/players")
def players():
    return store.players()


@app.get("/api/games")
def games():
    out = []
    for g in store.games():
        st = ev_model.reduce(store.events(g["game_id"]))
        out.append({**g, "seats": st["seats"], "ended": st["ended"], "winner": st["winner"], "turn": st["turn"]})
    return out


@app.post("/api/games")
async def create_game(body: GameIn, req: Request):
    g = store.create_game(body.label)
    seats = []
    for i, s in enumerate(body.seats):
        p = store.upsert_player(s.name)
        seats.append({"seat": i, "player_id": p["player_id"], "name": p["name"],
                      "commander_name": s.commander_name, "commander_oracle_id": s.commander_oracle_id,
                      "partner_name": s.partner_name, "partner_oracle_id": s.partner_oracle_id})
    first = EventIn(event_id=f"{g['game_id']}-start", client_id=body.client_id, client_seq=0,
                    type="game_started", payload={"seats": seats, "starting_life": body.starting_life})
    row = store.append(g["game_id"], first.model_dump(), _login(req))
    await _publish(g["game_id"], row)
    return {**g, "state": ev_model.reduce([row]), "last_seq": row["server_seq"]}


@app.get("/api/games/{gid}")
def game(gid: str):
    g = store.game(gid)
    if not g:
        raise HTTPException(404)
    evs = store.events(gid)
    return {**g, "events": evs, "state": ev_model.reduce(evs), "last_seq": evs[-1]["server_seq"] if evs else 0}


@app.delete("/api/games/{gid}")
def delete_game(gid: str, req: Request):
    if not _may_delete(req):
        raise HTTPException(403, "only the owner may delete games")
    if not store.game(gid):
        raise HTTPException(404)
    store.delete_game(gid)
    return {"deleted": gid}


@app.post("/api/games/{gid}/events")
async def post_event(gid: str, body: EventIn, req: Request):
    if not store.game(gid):
        raise HTTPException(404)
    if body.type not in ev_model.EVENT_TYPES or body.type == "game_started":
        raise HTTPException(400, f"bad event type {body.type}")
    # validate by applying to current state
    evs = store.events(gid)
    try:
        ev_model.reduce(evs + [body.model_dump()])
    except (KeyError, ValueError, TypeError) as e:
        raise HTTPException(400, f"event rejected: {e}")
    row = store.append(gid, body.model_dump(), _login(req))
    await _publish(gid, row)
    return {"server_seq": row["server_seq"]}


async def _publish(gid: str, row: dict[str, Any]) -> None:
    for q in list(_subs[gid]):
        await q.put(row)


@app.get("/api/games/{gid}/stream")
async def stream(gid: str, req: Request):
    if not store.game(gid):
        raise HTTPException(404)
    after = int(req.headers.get("last-event-id") or req.query_params.get("after") or 0)
    q: asyncio.Queue = asyncio.Queue()
    _subs[gid].add(q)

    async def gen():
        try:
            for row in store.events(gid, after):
                yield _sse(row)
            while True:
                try:
                    row = await asyncio.wait_for(q.get(), timeout=20)
                    yield _sse(row)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                if await req.is_disconnected():
                    break
        finally:
            _subs[gid].discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _sse(row: dict[str, Any]) -> str:
    return f"id: {row['server_seq']}\nevent: ev\ndata: {json.dumps(row)}\n\n"


@app.get("/sw.js")
def sw():
    # served from root so the worker's scope covers "/" (static/sw.js alone could only control /static/)
    return FileResponse(os.path.join(STATIC, "sw.js"), media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/stacks")
def stacks_page():
    return FileResponse(os.path.join(STATIC, "sifter.html"))


@app.get("/sifter")
def sifter_page(req: Request):
    # the page's old name (Sifter is the sorter's own name): old links keep working, query string and all
    return RedirectResponse("/stacks" + (("?" + req.url.query) if req.url.query else ""), status_code=307)


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


app.mount("/static", StaticFiles(directory=STATIC), name="static")
