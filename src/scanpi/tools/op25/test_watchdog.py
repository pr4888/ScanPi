"""Unit tests for the OP25 status watchdog — pure-function logic.

Background: scanpi-v3's OP25 tool used to flag "no calls in 15m" all
evening/overnight because real CSWN dispatch traffic is bursty with 20+min
lulls.  The new watchdog applies time-of-day thresholds + a CC-hunting gate.

These tests never touch SDR hardware, OP25, or the bridge — they exercise
``evaluate_watchdog`` and ``_silence_threshold_s`` with synthetic clocks.

The watchdog module is loaded by file path (not via
``from scanpi.tools.op25 import ...``) so the test suite runs in environments
without fastapi installed — the package ``__init__.py`` imports fastapi and
would block test collection otherwise.

Run:    python -m pytest src/scanpi/tools/op25/test_watchdog.py -v
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import sys
import unittest
from pathlib import Path


# Load the watchdog module directly from disk so we don't import the OP25
# package (which depends on fastapi).
_HERE = Path(__file__).resolve()
_WATCHDOG_PATH = _HERE.parent / "watchdog.py"
_spec = importlib.util.spec_from_file_location("scanpi_op25_watchdog", _WATCHDOG_PATH)
assert _spec is not None and _spec.loader is not None
_watchdog = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_watchdog)
evaluate_watchdog = _watchdog.evaluate_watchdog
_silence_threshold_s = _watchdog.silence_threshold_s


def _ts(year, month, day, hour, minute=0):
    """Local-time naive timestamp helper. We use naive datetimes throughout
    because the production code calls ``fromtimestamp(now_ts)`` without a tz,
    so anything coming out is naive-local. Mirroring that keeps tests stable
    no matter what tz the CI runs in.
    """
    return dt.datetime(year, month, day, hour, minute).timestamp()


# --- _silence_threshold_s ----------------------------------------------------


class TestSilenceThreshold(unittest.TestCase):
    """Maps a local-time `datetime` to the max allowed silence in seconds."""

    def test_weekday_afternoon_is_15min(self):
        # Friday 14:00 → daytime dispatch window
        d = dt.datetime(2026, 5, 22, 14, 0)  # Fri
        self.assertEqual(_silence_threshold_s(d), 15 * 60)

    def test_weekday_late_night_is_30min(self):
        # Tuesday 23:00 → weeknight (window's "evening" = Tue, not weekend)
        d = dt.datetime(2026, 5, 19, 23, 0)  # Tue
        self.assertEqual(_silence_threshold_s(d), 30 * 60)
        # Wed 02:00 → still weekday night (belongs to Tue evening)
        d = dt.datetime(2026, 5, 20, 2, 0)  # Wed
        self.assertEqual(_silence_threshold_s(d), 30 * 60)

    def test_friday_late_night_counts_as_weekend(self):
        # Fri 23:00 → weekend evening (Fri night before Sat)
        d = dt.datetime(2026, 5, 22, 23, 0)  # Fri
        self.assertEqual(_silence_threshold_s(d), 60 * 60)

    def test_saturday_early_morning_is_weekend(self):
        # Sat 02:00 → belongs to Fri evening
        d = dt.datetime(2026, 5, 23, 2, 0)  # Sat
        self.assertEqual(_silence_threshold_s(d), 60 * 60)

    def test_sunday_early_morning_is_weekend(self):
        # Sun 02:00 → belongs to Sat evening
        d = dt.datetime(2026, 5, 24, 2, 0)  # Sun
        self.assertEqual(_silence_threshold_s(d), 60 * 60)

    def test_monday_early_morning_is_weeknight(self):
        # Mon 02:00 → belongs to Sun evening (still weekend!)
        d = dt.datetime(2026, 5, 25, 2, 0)  # Mon
        self.assertEqual(_silence_threshold_s(d), 60 * 60)
        # But Mon 23:00 → weeknight
        d = dt.datetime(2026, 5, 25, 23, 0)
        self.assertEqual(_silence_threshold_s(d), 30 * 60)


# --- evaluate_watchdog -------------------------------------------------------


class TestEvaluateWatchdog(unittest.TestCase):
    """The full decision: healthy + suffix from clock + last_call + hunting."""

    def test_warmup_window_always_healthy(self):
        """First 15 min of decoder uptime is silenced — boot/lock period."""
        now = _ts(2026, 5, 22, 14, 0)
        started = now - 60  # 1 min ago
        h, suffix = evaluate_watchdog(
            now_ts=now, last_call_ts=None,
            started_at=started, cc_hunting=True,
        )
        self.assertTrue(h)
        self.assertEqual(suffix, "")

    def test_day_short_lull_healthy(self):
        # 14:00 (day), last call 5min ago — under 15min, fine.
        now = _ts(2026, 5, 22, 14, 0)
        h, suffix = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 5 * 60,
            started_at=now - 60 * 60, cc_hunting=False,
        )
        self.assertTrue(h)
        self.assertEqual(suffix, "")

    def test_day_long_lull_with_hunting_is_unhealthy(self):
        # 14:00 weekday, 20min silence, hunting → flag.
        now = _ts(2026, 5, 22, 14, 0)
        h, suffix = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 20 * 60,
            started_at=now - 60 * 60, cc_hunting=True,
        )
        self.assertFalse(h)
        self.assertIn("hunting", suffix)
        self.assertIn("20m", suffix)

    def test_day_long_lull_without_hunting_is_quiet_not_failure(self):
        # 14:00 weekday, 20min silence, CC locked → info, not warning.
        now = _ts(2026, 5, 22, 14, 0)
        h, suffix = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 20 * 60,
            started_at=now - 60 * 60, cc_hunting=False,
        )
        self.assertTrue(h)
        self.assertIn("quiet", suffix)
        self.assertIn("CC locked", suffix)

    # --- The three required spec checkpoints --------------------------------

    def test_14_00_weekday_15min_silence_is_unhealthy_if_hunting(self):
        """At 14:00 the threshold IS 15min — past it + hunting = warn."""
        now = _ts(2026, 5, 22, 14, 0)  # Friday 14:00
        # 16 min of silence (threshold 15min day)
        h, _ = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 16 * 60,
            started_at=now - 60 * 60, cc_hunting=True,
        )
        self.assertFalse(h)

    def test_23_00_weekend_night_30min_silence_is_healthy(self):
        """The old logic would flag this — new logic allows up to 60min."""
        # Saturday 23:00 → weekend night, threshold 60min
        now = _ts(2026, 5, 23, 23, 0)  # Saturday
        h, suffix = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 30 * 60,  # 30min silence
            started_at=now - 2 * 60 * 60,
            cc_hunting=True,  # even when hunting!
        )
        self.assertTrue(h, f"weekend night 30min silence should pass, got suffix={suffix!r}")

    def test_sunday_02_00_45min_silence_is_healthy(self):
        """Sunday 02:00 → weekend night (Sat evening), threshold 60min."""
        now = _ts(2026, 5, 24, 2, 0)  # Sunday 02:00 = Sat evening night
        h, _ = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 45 * 60,  # 45min silence
            started_at=now - 3 * 60 * 60,
            cc_hunting=True,
        )
        self.assertTrue(h)

    def test_sunday_02_00_70min_silence_flags(self):
        """Past the 60min weekend-night threshold WITH hunting → warn."""
        now = _ts(2026, 5, 24, 2, 0)  # Sunday 02:00
        h, suffix = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 70 * 60,
            started_at=now - 3 * 60 * 60,
            cc_hunting=True,
        )
        self.assertFalse(h)
        self.assertIn("70m", suffix)

    def test_weeknight_45min_silence_flags_when_hunting(self):
        """Tuesday 23:00, 45min silence past 30min weeknight threshold."""
        now = _ts(2026, 5, 19, 23, 0)  # Tuesday
        h, _ = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 45 * 60,
            started_at=now - 3 * 60 * 60,
            cc_hunting=True,
        )
        self.assertFalse(h)

    def test_weeknight_25min_silence_is_healthy(self):
        """Tuesday 23:00, 25min silence under 30min weeknight threshold."""
        now = _ts(2026, 5, 19, 23, 0)
        h, suffix = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 25 * 60,
            started_at=now - 3 * 60 * 60,
            cc_hunting=True,
        )
        self.assertTrue(h)
        self.assertEqual(suffix, "")

    # --- Recovery / immediate clear -----------------------------------------

    def test_brand_new_call_clears_warning_immediately(self):
        """The instant a call lands, healthy flips back to True even if the
        prior status() returned False — pure-function semantics make this
        automatic (the next call passes a newer last_call_ts)."""
        now = _ts(2026, 5, 22, 14, 0)
        # First eval: 30min of silence with hunting → unhealthy
        h1, _ = evaluate_watchdog(
            now_ts=now, last_call_ts=now - 30 * 60,
            started_at=now - 60 * 60, cc_hunting=True,
        )
        self.assertFalse(h1)
        # New call lands at "now"; re-eval same instant.
        h2, suffix = evaluate_watchdog(
            now_ts=now, last_call_ts=now,
            started_at=now - 60 * 60, cc_hunting=True,
        )
        self.assertTrue(h2)
        self.assertEqual(suffix, "")


if __name__ == "__main__":
    unittest.main()
