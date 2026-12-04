"""SQLite: WAL mode, one writer, server_seq assigned inside a transaction."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any

DB_PATH = os.environ.get("OVERLORD_DB", os.path.join(os.path.dirname(__file__), "..", "data", "overlord.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
  player_id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS games (
  game_id TEXT PRIMARY KEY,
  created_at REAL NOT NULL,
  ended_at REAL,
  label TEXT
);
CREATE TABLE IF NOT EXISTS events (
  server_seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  game_id TEXT NOT NULL REFERENCES games(game_id),
  client_id TEXT NOT NULL,
  client_seq INTEGER NOT NULL,
  actor_seat INTEGER,
  actor_login TEXT,
  type TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at REAL,
  received_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_game ON events(game_id, server_seq);
"""

_lock = threading.Lock()


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    con = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    return con


class Store:
    def __init__(self, path: str | None = None):
        global DB_PATH
        if path:
            DB_PATH = path
        self.con = connect()

    # players -------------------------------------------------------------
    def upsert_player(self, name: str) -> dict[str, Any]:
        name = name.strip()
        with _lock:
            row = self.con.execute("SELECT * FROM players WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
            if row:
                return dict(row)
            pid = uuid.uuid4().hex[:12]
            self.con.execute("INSERT INTO players VALUES (?,?,?)", (pid, name, time.time()))
            return {"player_id": pid, "name": name}

    def players(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.con.execute("SELECT * FROM players ORDER BY name")]

    # games ---------------------------------------------------------------
    def create_game(self, label: str | None = None) -> dict[str, Any]:
        gid = uuid.uuid4().hex[:10]
        with _lock:
            self.con.execute("INSERT INTO games (game_id, created_at, label) VALUES (?,?,?)", (gid, time.time(), label))
        return {"game_id": gid, "created_at": time.time(), "label": label}

    def games(self, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(r) for r in self.con.execute(
            "SELECT * FROM games ORDER BY created_at DESC LIMIT ?", (limit,))]

    def game(self, gid: str) -> dict[str, Any] | None:
        r = self.con.execute("SELECT * FROM games WHERE game_id = ?", (gid,)).fetchone()
        return dict(r) if r else None

    def delete_game(self, gid: str) -> None:
        with _lock:
            self.con.execute("BEGIN")
            self.con.execute("DELETE FROM events WHERE game_id = ?", (gid,))
            self.con.execute("DELETE FROM games WHERE game_id = ?", (gid,))
            self.con.execute("COMMIT")

    # events --------------------------------------------------------------
    def append(self, gid: str, ev: dict[str, Any], actor_login: str | None = None) -> dict[str, Any]:
        """Insert one event, assign server_seq. Idempotent on event_id."""
        with _lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                existing = self.con.execute("SELECT * FROM events WHERE event_id = ?", (ev["event_id"],)).fetchone()
                if existing:
                    self.con.execute("COMMIT")
                    return self._row(existing)
                now = time.time()
                self.con.execute(
                    "INSERT INTO events (event_id, game_id, client_id, client_seq, actor_seat, actor_login, type, payload, created_at, received_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (ev["event_id"], gid, ev["client_id"], int(ev.get("client_seq", 0)), ev.get("actor_seat"),
                     actor_login, ev["type"], json.dumps(ev.get("payload") or {}), ev.get("created_at"), now))
                if ev["type"] == "game_end":
                    self.con.execute("UPDATE games SET ended_at = ? WHERE game_id = ?", (now, gid))
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise
            row = self.con.execute("SELECT * FROM events WHERE event_id = ?", (ev["event_id"],)).fetchone()
            return self._row(row)

    def events(self, gid: str, after: int = 0) -> list[dict[str, Any]]:
        return [self._row(r) for r in self.con.execute(
            "SELECT * FROM events WHERE game_id = ? AND server_seq > ? ORDER BY server_seq", (gid, after))]

    @staticmethod
    def _row(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        return d
