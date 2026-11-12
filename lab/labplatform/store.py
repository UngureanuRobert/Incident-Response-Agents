"""SQLite persistence for the lab platform: revisions, runtime events, changes, secrets, operations."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
  workload TEXT NOT NULL,
  revision INTEGER NOT NULL,
  version TEXT NOT NULL,
  image TEXT NOT NULL,
  env TEXT NOT NULL,
  change_cause TEXT NOT NULL,
  deployed_by TEXT NOT NULL,
  deployed_at REAL NOT NULL,
  hidden INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (workload, revision)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  workload TEXT NOT NULL,
  type TEXT NOT NULL,
  attributes TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_at ON events(at);
CREATE TABLE IF NOT EXISTS changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  kind TEXT NOT NULL,
  target TEXT NOT NULL,
  summary TEXT NOT NULL,
  actor TEXT NOT NULL,
  details TEXT NOT NULL,
  hidden INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS secrets (
  name TEXT NOT NULL,
  version INTEGER NOT NULL,
  value TEXT NOT NULL,
  created_at REAL NOT NULL,
  expires_at REAL,
  created_by TEXT NOT NULL,
  PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS operations (
  key TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  result TEXT,
  created_at REAL NOT NULL,
  finished_at REAL
);
CREATE TABLE IF NOT EXISTS counters (
  workload TEXT NOT NULL,
  name TEXT NOT NULL,
  value REAL NOT NULL,
  PRIMARY KEY (workload, name)
);
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.execute("PRAGMA journal_mode=WAL")

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def _all(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ---------------------------------------------------------------- revisions
    def latest_revision(self, workload: str) -> dict | None:
        rows = self._all("SELECT * FROM revisions WHERE workload=? ORDER BY revision DESC LIMIT 1", (workload,))
        return _decode_rev(rows[0]) if rows else None

    def revision(self, workload: str, revision: int) -> dict | None:
        rows = self._all("SELECT * FROM revisions WHERE workload=? AND revision=?", (workload, revision))
        return _decode_rev(rows[0]) if rows else None

    def revisions(self, workload: str | None = None, since: float | None = None, include_hidden: bool = False) -> list[dict]:
        sql = "SELECT * FROM revisions WHERE 1=1"
        params: list[Any] = []
        if workload:
            sql += " AND workload=?"
            params.append(workload)
        if since is not None:
            sql += " AND deployed_at>=?"
            params.append(since)
        if not include_hidden:
            sql += " AND hidden=0"
        sql += " ORDER BY deployed_at"
        return [_decode_rev(r) for r in self._all(sql, tuple(params))]

    def add_revision(self, workload: str, version: str, image: str, env: dict[str, str], change_cause: str,
                     deployed_by: str, hidden: bool = False, at: float | None = None) -> dict:
        with self._lock:
            latest = self.latest_revision(workload)
            number = (latest["revision"] + 1) if latest else 1
            self._exec(
                "INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?)",
                (workload, number, version, image, json.dumps(env, sort_keys=True), change_cause, deployed_by, at or time.time(), int(hidden)),
            )
            return self.revision(workload, number)  # type: ignore[return-value]

    # ---------------------------------------------------------------- events
    def add_event(self, workload: str, type_: str, attributes: dict, at: float | None = None) -> None:
        self._exec("INSERT INTO events (at, workload, type, attributes) VALUES (?,?,?,?)",
                   (at or time.time(), workload, type_, json.dumps(attributes)))

    def events(self, since: float, until: float | None = None, workload: str | None = None, limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM events WHERE at>=?"
        params: list[Any] = [since]
        if until is not None:
            sql += " AND at<=?"
            params.append(until)
        if workload:
            sql += " AND workload=?"
            params.append(workload)
        sql += " ORDER BY at DESC LIMIT ?"
        params.append(limit)
        rows = self._all(sql, tuple(params))
        for r in rows:
            r["attributes"] = json.loads(r["attributes"])
        return list(reversed(rows))

    # ---------------------------------------------------------------- changes
    def add_change(self, kind: str, target: str, summary: str, actor: str, details: dict, hidden: bool = False,
                   at: float | None = None) -> None:
        self._exec("INSERT INTO changes (at, kind, target, summary, actor, details, hidden) VALUES (?,?,?,?,?,?,?)",
                   (at or time.time(), kind, target, summary, actor, json.dumps(details), int(hidden)))

    def changes(self, since: float, until: float | None = None) -> list[dict]:
        sql = "SELECT * FROM changes WHERE hidden=0 AND at>=?"
        params: list[Any] = [since]
        if until is not None:
            sql += " AND at<=?"
            params.append(until)
        rows = self._all(sql + " ORDER BY at", tuple(params))
        for r in rows:
            r["details"] = json.loads(r["details"])
        return rows

    # ---------------------------------------------------------------- secrets
    def secret(self, name: str, version: int | None = None) -> dict | None:
        if version is None:
            rows = self._all("SELECT * FROM secrets WHERE name=? ORDER BY version DESC LIMIT 1", (name,))
        else:
            rows = self._all("SELECT * FROM secrets WHERE name=? AND version=?", (name, version))
        return rows[0] if rows else None

    def secret_versions(self, name: str) -> list[dict]:
        return self._all("SELECT * FROM secrets WHERE name=? ORDER BY version", (name,))

    def secret_names(self) -> list[str]:
        return [r["name"] for r in self._all("SELECT DISTINCT name FROM secrets ORDER BY name")]

    def add_secret_version(self, name: str, value: str, created_by: str, expires_at: float | None = None,
                           at: float | None = None) -> dict:
        with self._lock:
            latest = self.secret(name)
            version = (latest["version"] + 1) if latest else 1
            self._exec("INSERT INTO secrets VALUES (?,?,?,?,?,?)", (name, version, value, at or time.time(), expires_at, created_by))
            return self.secret(name, version)  # type: ignore[return-value]

    def set_secret_expiry(self, name: str, version: int, expires_at: float | None) -> None:
        self._exec("UPDATE secrets SET expires_at=? WHERE name=? AND version=?", (expires_at, name, version))

    def truncate_secret_versions(self, name: str, keep_version: int) -> None:
        self._exec("DELETE FROM secrets WHERE name=? AND version>?", (name, keep_version))

    # ---------------------------------------------------------------- operations (idempotency)
    def operation(self, key: str) -> dict | None:
        rows = self._all("SELECT * FROM operations WHERE key=?", (key,))
        if not rows:
            return None
        row = rows[0]
        row["result"] = json.loads(row["result"]) if row["result"] else None
        return row

    def begin_operation(self, key: str, kind: str) -> tuple[bool, dict | None]:
        """Returns (is_new, existing). Insert-or-get makes write endpoints exactly-once per key."""
        with self._lock:
            existing = self.operation(key)
            if existing:
                return False, existing
            self._exec("INSERT INTO operations (key, kind, status, created_at) VALUES (?,?,?,?)", (key, kind, "running", time.time()))
            return True, None

    def finish_operation(self, key: str, status: str, result: dict) -> None:
        self._exec("UPDATE operations SET status=?, result=?, finished_at=? WHERE key=?", (status, json.dumps(result), time.time(), key))

    # ---------------------------------------------------------------- counters
    def incr(self, workload: str, name: str, by: float = 1.0) -> None:
        with self._lock:
            self._exec(
                "INSERT INTO counters (workload, name, value) VALUES (?,?,?) "
                "ON CONFLICT(workload, name) DO UPDATE SET value = value + excluded.value",
                (workload, name, by),
            )

    def counters(self) -> list[dict]:
        return self._all("SELECT * FROM counters")


def _decode_rev(row: dict) -> dict:
    row = dict(row)
    row["env"] = json.loads(row["env"])
    row["hidden"] = bool(row["hidden"])
    return row
