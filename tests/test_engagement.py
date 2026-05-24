"""Unit tests for scanpi.engagement — player-engagement event log.

Each test points the module at a temp DB via :func:`set_db_path` so the
real ``~/scanpi/engagement.db`` is never touched. The fixture also
resets module-level connection state between tests.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from scanpi import engagement


@pytest.fixture(autouse=True)
def isolated_db(tmp_path: Path):
    """Point the module at a per-test SQLite file and tear it down after."""
    db_path = tmp_path / "engagement.db"
    engagement.set_db_path(db_path)
    yield db_path
    # Reset so unrelated test ordering doesn't leak state.
    engagement.set_db_path(None)


# ----- log_event -------------------------------------------------------------


def test_log_event_roundtrip_returns_id():
    rid = engagement.log_event("op25", 42, "played",
                               tg_name="Groton Town PD", duration_s=4.2)
    assert isinstance(rid, int) and rid > 0
    rows = engagement.recent(limit=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["tool"] == "op25"
    assert row["call_id"] == 42
    assert row["event"] == "played"
    assert row["tg_name"] == "Groton Town PD"
    assert row["duration_s"] == pytest.approx(4.2)
    assert row["ts"] > 0


def test_log_event_rejects_invalid_event_name():
    """Unknown event names are dropped — schema TEXT column would
    otherwise silently store typos that break the ranker."""
    assert engagement.log_event("op25", 1, "playd") is None
    assert engagement.log_event("op25", 1, "") is None
    assert engagement.recent() == []


def test_log_event_rejects_empty_tool():
    assert engagement.log_event("", 1, "played") is None
    assert engagement.log_event(None, 1, "played") is None  # type: ignore[arg-type]
    assert engagement.recent() == []


def test_log_event_rejects_non_numeric_call_id():
    assert engagement.log_event("op25", "abc", "played") is None  # type: ignore[arg-type]
    assert engagement.recent() == []


def test_log_event_accepts_all_valid_events():
    for ev in ["played", "skipped", "starred", "unstarred"]:
        rid = engagement.log_event("op25", 100, ev, tg_name="X")
        assert rid is not None, f"event {ev!r} unexpectedly rejected"
    assert len(engagement.recent()) == 4


def test_log_event_persists_null_optional_fields():
    """duration_s + tg_name are optional — NULLs should round-trip."""
    rid = engagement.log_event("gmrs", 7, "skipped")
    assert rid is not None
    row = engagement.recent()[0]
    assert row["tg_name"] is None
    assert row["duration_s"] is None


# ----- tg_stats -------------------------------------------------------------


def test_tg_stats_counts_each_event_kind():
    # 3 plays, 1 skip, 2 stars, 1 unstar on TG "A"
    for _ in range(3):
        engagement.log_event("op25", 1, "played", tg_name="A", duration_s=2.0)
    engagement.log_event("op25", 2, "skipped", tg_name="A")
    engagement.log_event("op25", 3, "starred", tg_name="A")
    engagement.log_event("op25", 3, "starred", tg_name="A")
    engagement.log_event("op25", 3, "unstarred", tg_name="A")
    # Unrelated TG to confirm scoping
    engagement.log_event("op25", 99, "played", tg_name="B")

    s = engagement.tg_stats("A", hours=24)
    assert s["plays"] == 3
    assert s["skips"] == 1
    assert s["stars"] == 1   # 2 starred - 1 unstarred
    assert s["total"] == 7

    s_b = engagement.tg_stats("B", hours=24)
    assert s_b == {"plays": 1, "skips": 0, "stars": 0, "total": 1}


def test_tg_stats_stars_floor_at_zero():
    """Net stars can't go negative even if user unstarred more than they
    starred (the ranker treats 0 stars as 'no signal', never punishes)."""
    engagement.log_event("op25", 1, "starred", tg_name="A")
    engagement.log_event("op25", 1, "unstarred", tg_name="A")
    engagement.log_event("op25", 1, "unstarred", tg_name="A")
    s = engagement.tg_stats("A", hours=24)
    assert s["stars"] == 0


def test_tg_stats_respects_time_window():
    """Events older than ``hours`` are excluded."""
    now = time.time()
    # 2 events 8 days ago → outside a 168h (7d) window
    engagement.log_event("op25", 1, "played", tg_name="A", duration_s=1.0,
                         ts=now - 8 * 86400)
    engagement.log_event("op25", 2, "played", tg_name="A", duration_s=1.0,
                         ts=now - 8 * 86400)
    # 1 event 1h ago → inside
    engagement.log_event("op25", 3, "played", tg_name="A", duration_s=1.0,
                         ts=now - 3600)
    s = engagement.tg_stats("A", hours=168)
    assert s["plays"] == 1
    # A 240h window catches all three
    s_wide = engagement.tg_stats("A", hours=240)
    assert s_wide["plays"] == 3


def test_tg_stats_unknown_tg_returns_zeros():
    s = engagement.tg_stats("never-existed", hours=24)
    assert s == {"plays": 0, "skips": 0, "stars": 0, "total": 0}


def test_tg_stats_empty_tg_returns_zeros():
    """Empty tg_name short-circuits — avoids matching the NULL bucket."""
    engagement.log_event("op25", 1, "played", tg_name=None)
    s = engagement.tg_stats("", hours=24)
    assert s == {"plays": 0, "skips": 0, "stars": 0, "total": 0}


# ----- recent() -------------------------------------------------------------


def test_recent_returns_newest_first():
    now = time.time()
    engagement.log_event("op25", 1, "played", tg_name="A", ts=now - 30)
    engagement.log_event("op25", 2, "played", tg_name="A", ts=now - 10)
    engagement.log_event("op25", 3, "played", tg_name="A", ts=now)
    rows = engagement.recent(limit=10)
    assert [r["call_id"] for r in rows] == [3, 2, 1]


def test_recent_pagination_via_limit_and_offset():
    for i in range(25):
        engagement.log_event("op25", i, "played", tg_name="A",
                             ts=time.time() + i)  # strictly increasing ts
    first = engagement.recent(limit=10, offset=0)
    second = engagement.recent(limit=10, offset=10)
    third = engagement.recent(limit=10, offset=20)
    assert len(first) == 10
    assert len(second) == 10
    assert len(third) == 5  # only 5 left after offset=20
    # Page 1 = ids 24..15; page 2 = 14..5; page 3 = 4..0
    assert [r["call_id"] for r in first] == list(range(24, 14, -1))
    assert [r["call_id"] for r in second] == list(range(14, 4, -1))
    assert [r["call_id"] for r in third] == list(range(4, -1, -1))


def test_recent_clamps_extreme_limits():
    """A bad caller can't request 10M rows; an absurd limit is silently
    clamped down to 1000."""
    for i in range(5):
        engagement.log_event("op25", i, "played", tg_name="A")
    # huge limit clamps without erroring
    rows = engagement.recent(limit=10_000_000)
    assert len(rows) == 5
    # zero / negative limits clamp to >=1 (returning at most one row)
    rows0 = engagement.recent(limit=0)
    assert len(rows0) == 1


def test_recent_returns_empty_on_no_data():
    assert engagement.recent() == []


# ----- DB resilience --------------------------------------------------------


def test_log_event_degrades_when_db_unwritable(tmp_path: Path, monkeypatch):
    """If the DB can't be opened, log_event returns None instead of raising.
    Engagement is non-critical telemetry — never crash the caller."""
    # Point at a path that can't be created (under a regular file, not a dir).
    bogus = tmp_path / "regularfile" / "nope.db"
    bogus.parent.write_text("not a dir")
    engagement.set_db_path(bogus)
    assert engagement.log_event("op25", 1, "played") is None
    # Subsequent reads also degrade gracefully.
    assert engagement.recent() == []
    assert engagement.tg_stats("A", hours=24) == {
        "plays": 0, "skips": 0, "stars": 0, "total": 0,
    }
