"""Engagement event log — what the listener actually does with each call.

Records play / skip / star events keyed to (tool, call_id) so the NUC's
relevance ranker can later learn which TGs the user cares about.

Per docs/architecture-vision.md §3 punch-list item #2: this module is the
data-collection long pole that unblocks ML option (b) — Beta-posterior
per-TG ranking via Thompson sampling. The Pis just *collect* the signal;
the NUC consumes it.

Storage: SQLite at ``~/scanpi/engagement.db`` (override with the
``SCANPI_ENGAGEMENT_DB`` env var or ``set_db_path()`` for tests). Schema
is created on first use; concurrent writers are serialized via SQLite's
default file lock. All writes are best-effort — callers should not
crash if the DB is unwritable.

Public API (intentionally small):
    * :func:`log_event`     — record one event
    * :func:`recent`        — paginated newest-first feed
    * :func:`tg_stats`      — per-tg counters over a time window
    * :func:`set_db_path`   — override storage path (tests / CLI)
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger(__name__)


# Acceptable event names. Kept narrow so the schema's TEXT column doesn't
# silently swallow typos that the ranker would then misinterpret.
VALID_EVENTS: frozenset[str] = frozenset(
    {"played", "skipped", "starred", "unstarred"}
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    tool TEXT NOT NULL,
    call_id INTEGER NOT NULL,
    tg_name TEXT,
    event TEXT NOT NULL,
    duration_s REAL
);
CREATE INDEX IF NOT EXISTS events_ts_idx ON events(ts);
CREATE INDEX IF NOT EXISTS events_tg_idx ON events(tg_name);
"""


# Module-level connection (lazy) + lock. SQLite connections are not safe
# to share across threads without serialization; the lock guarantees a
# single writer at a time. Read-mostly workloads still benefit because
# every call here is a single short statement.
_conn: Optional[sqlite3.Connection] = None
_conn_path: Optional[Path] = None
_lock = threading.Lock()


def _default_db_path() -> Path:
    """Resolve the DB location. Env var wins so tests / CI can isolate."""
    env = os.environ.get("SCANPI_ENGAGEMENT_DB")
    if env:
        return Path(env)
    return Path.home() / "scanpi" / "engagement.db"


def set_db_path(path: Path | str | None) -> None:
    """Override the DB path. ``None`` resets to the default resolver.

    Closes any open connection so the next call re-opens at the new path.
    Used by tests + by the CLI to point at an alternate engagement.db.
    """
    global _conn, _conn_path
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                log.debug("engagement DB close raised", exc_info=True)
            _conn = None
        _conn_path = Path(path) if path is not None else None


def _get_conn() -> sqlite3.Connection | None:
    """Open (or return cached) connection. ``None`` on persistent failure
    so callers can degrade gracefully — engagement is non-critical data."""
    global _conn, _conn_path
    if _conn is not None:
        return _conn
    path = _conn_path or _default_db_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None → autocommit; check_same_thread=False so the
        # FastAPI worker pool can call from any thread (the module-level
        # lock above re-serializes writes).
        conn = sqlite3.connect(
            str(path), isolation_level=None, check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        _conn = conn
        _conn_path = path
        return conn
    except Exception:
        log.exception("failed to open engagement DB at %s", path)
        return None


# ---------------------------------------------------------------- writes


def log_event(
    tool: str,
    call_id: int,
    event: str,
    tg_name: str | None = None,
    duration_s: float | None = None,
    ts: float | None = None,
) -> int | None:
    """Record one engagement event.

    Returns the new row id, or ``None`` if the write was rejected /
    failed. Failures are logged but never raised — engagement collection
    must not crash the calling endpoint.

    Parameters
    ----------
    tool : str
        Tool id (``op25``, ``gmrs``, ...). Required and non-empty.
    call_id : int
        Call id *within that tool's own DB*. The (tool, call_id) pair is
        the cross-tool key.
    event : str
        One of :data:`VALID_EVENTS`.
    tg_name : str | None
        Denormalized TG / channel label for query convenience. The
        per-tg index is on this column so ``tg_stats`` is cheap.
    duration_s : float | None
        For ``played`` events: actual elapsed playback at the moment of
        emit. Not the clip length — the listener may pause / skip mid-call.
    ts : float | None
        Override the event timestamp (test seam). Defaults to ``time.time()``.
    """
    if not isinstance(tool, str) or not tool:
        log.debug("engagement.log_event: missing tool")
        return None
    if event not in VALID_EVENTS:
        log.debug("engagement.log_event: bad event %r", event)
        return None
    try:
        call_id_int = int(call_id)
    except (TypeError, ValueError):
        log.debug("engagement.log_event: bad call_id %r", call_id)
        return None
    conn = _get_conn()
    if conn is None:
        return None
    ts_val = float(ts) if ts is not None else time.time()
    with _lock:
        try:
            cur = conn.execute(
                "INSERT INTO events (ts, tool, call_id, tg_name, event, duration_s) "
                "VALUES (?,?,?,?,?,?)",
                (ts_val, tool, call_id_int, tg_name, event, duration_s),
            )
            return cur.lastrowid
        except Exception:
            log.exception("engagement insert failed")
            return None


# ---------------------------------------------------------------- reads


def recent(limit: int = 50, offset: int = 0) -> list[dict]:
    """Return the most recent events newest-first.

    ``limit`` is clamped to [1, 1000] so a bad API caller can't request
    a 10M-row scan. ``offset`` enables simple pagination.
    """
    try:
        lim = max(1, min(int(limit), 1000))
        off = max(0, int(offset))
    except (TypeError, ValueError):
        return []
    conn = _get_conn()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT * FROM events ORDER BY ts DESC LIMIT ? OFFSET ?",
            (lim, off),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        log.exception("engagement recent() failed")
        return []


def tg_stats(tg_name: str, hours: float = 168.0) -> dict:
    """Per-TG counters over a time window.

    Returns ``{plays, skips, stars, total}``. ``stars`` is the *net*
    count (``starred - unstarred``) clamped at 0 — i.e. how many calls
    in the window the user thought were keepers. ``total`` is the raw
    row count, useful as a denominator.
    """
    if not tg_name:
        return {"plays": 0, "skips": 0, "stars": 0, "total": 0}
    conn = _get_conn()
    if conn is None:
        return {"plays": 0, "skips": 0, "stars": 0, "total": 0}
    since = time.time() - max(0.0, float(hours)) * 3600
    try:
        rows = conn.execute(
            "SELECT event, COUNT(*) AS n FROM events "
            "WHERE tg_name = ? AND ts >= ? GROUP BY event",
            (tg_name, since),
        ).fetchall()
    except Exception:
        log.exception("engagement tg_stats() failed for %r", tg_name)
        return {"plays": 0, "skips": 0, "stars": 0, "total": 0}
    counts = {r["event"]: r["n"] for r in rows}
    plays = int(counts.get("played", 0))
    skips = int(counts.get("skipped", 0))
    stars_pos = int(counts.get("starred", 0))
    stars_neg = int(counts.get("unstarred", 0))
    total = int(sum(counts.values()))
    return {
        "plays": plays,
        "skips": skips,
        "stars": max(0, stars_pos - stars_neg),
        "total": total,
    }
