"""Private SQLite transactions for reminder state and the durable outbox."""

import json
import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

DATABASE_NAME = "runtime.sqlite3"
_ACTIVE = ContextVar("plan_tracker_runtime_transaction", default=None)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS documents (name TEXT PRIMARY KEY, body TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS delivery (
        id TEXT PRIMARY KEY, plan_name TEXT NOT NULL, event_key TEXT NOT NULL,
        route TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', available REAL NOT NULL,
        lease TEXT, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT, settled REAL, retry_at REAL, UNIQUE(event_key, route)
    )""",
    "CREATE INDEX IF NOT EXISTS delivery_ready ON delivery(route, state, available, created)",
    "CREATE INDEX IF NOT EXISTS delivery_plan ON delivery(plan_name)",
    "CREATE INDEX IF NOT EXISTS delivery_page ON delivery(route, state, created, id)",
    "CREATE TABLE IF NOT EXISTS daily_plan (plan_name TEXT PRIMARY KEY, body TEXT NOT NULL)",
)
_SCHEMA_VERSION = 3


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@contextmanager
def transaction(root: Path, *, write: bool = True):
    root = root.resolve()
    active = _ACTIVE.get()
    if active is not None:
        if active[0] != root:
            raise RuntimeError("runtime transaction spans multiple data directories")
        yield active[1]
        return

    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / DATABASE_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            db.execute("PRAGMA journal_mode=WAL")
        if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
            db.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                db.execute(statement)
            if "retry_at" not in {row["name"] for row in db.execute("PRAGMA table_info(delivery)")}:
                db.execute("ALTER TABLE delivery ADD COLUMN retry_at REAL")
                db.execute("UPDATE delivery SET retry_at=available WHERE state='pending' AND attempts>0 AND error IS NOT 'policy_deferred'")
            db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            db.commit()
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        callbacks = []
        token = _ACTIVE.set((root, db, callbacks))
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            _ACTIVE.reset(token)
    finally:
        db.close()
    for callback in callbacks:
        callback()


def after_commit(callback) -> None:
    active = _ACTIVE.get()
    if active is None:
        callback()
    else:
        active[2].append(callback)


def read_legacy(path: Path, default: dict) -> dict:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    if not isinstance(body, dict):
        raise ValueError(f"invalid legacy state in {path.name}")
    return body


@contextmanager
def document(path: Path, default: dict, *, write: bool = True):
    """Import a legacy document on first write and preserve the source file."""
    with transaction(path.parent, write=write) as db:
        row = db.execute("SELECT body FROM documents WHERE name=?", (path.name,)).fetchone()
        body = json.loads(row["body"]) if row else read_legacy(path, default)
        previous = encode(body) if write else None
        yield body
        if write:
            updated = encode(body)
            if row is None or updated != previous:
                db.execute(
                    """INSERT INTO documents(name, body) VALUES (?, ?)
                       ON CONFLICT(name) DO UPDATE SET body=excluded.body""",
                    (path.name, updated),
                )
