#!/usr/bin/env python3
"""Lokale SQLite-queue op de Pi: lezen en (later) pushen zijn gescheiden.

De reader schrijft elke meting weg; de pusher haalt ze op en markeert ze pas
na een 200 van herm als verzonden. Valt wifi of herm weg, dan loopt de queue op
en wordt de achterstand later alsnog gepusht (herm dedupe't op epoch).
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    epoch INTEGER PRIMARY KEY,      -- seconde (UTC); dedupe-sleutel van de merge
    payload TEXT NOT NULL,          -- de sample-JSON zoals hij gepusht wordt
    created INTEGER NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_sent ON samples(sent, epoch);
"""
MAX_QUEUE = 200_000        # ~ weken aan 30 s-metingen
KEEP_SENT_DAYS = 7


def connect(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def put(conn: sqlite3.Connection, epoch: int, sample: dict) -> bool:
    """Sla één sample op. False als dit epoch er al in staat."""
    try:
        conn.execute(
            "INSERT INTO samples (epoch, payload, created) VALUES (?, ?, ?)",
            (epoch, json.dumps(sample, ensure_ascii=False), int(time.time())),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def pending(conn: sqlite3.Connection, limit: int = 500) -> list[tuple[int, dict]]:
    rows = conn.execute(
        "SELECT epoch, payload FROM samples WHERE sent = 0 ORDER BY epoch LIMIT ?",
        (limit,),
    ).fetchall()
    return [(e, json.loads(p)) for e, p in rows]


def mark_sent(conn: sqlite3.Connection, epochs: list[int]) -> None:
    conn.executemany("UPDATE samples SET sent = 1, last_error = NULL WHERE epoch = ?",
                     [(e,) for e in epochs])
    conn.commit()


def mark_failed(conn: sqlite3.Connection, epochs: list[int], err: str) -> None:
    conn.executemany(
        "UPDATE samples SET attempts = attempts + 1, last_error = ? WHERE epoch = ?",
        [(str(err)[:300], e) for e in epochs],
    )
    conn.commit()


def stats(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(MIN(epoch), 0), COALESCE(MAX(epoch), 0) "
        "FROM samples WHERE sent = 0"
    ).fetchone()
    return {"pending": row[0], "oldest": row[1], "newest": row[2]}


def prune(conn: sqlite3.Connection) -> int:
    """Ruim oude verzonden rijen en een te lange queue op (SD-kaart ontzien)."""
    cutoff = int(time.time()) - KEEP_SENT_DAYS * 86400
    cur = conn.execute("DELETE FROM samples WHERE sent = 1 AND epoch < ?", (cutoff,))
    n = cur.rowcount or 0
    total = conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
    if total > MAX_QUEUE:
        cur = conn.execute("DELETE FROM samples WHERE epoch IN "
                           "(SELECT epoch FROM samples WHERE sent = 1 ORDER BY epoch LIMIT ?)",
                           (total - MAX_QUEUE,))
        n += cur.rowcount or 0
    conn.commit()
    return n
