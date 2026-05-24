"""Per-TG Poisson anomaly burst detector — docs/architecture-vision.md §3 #4.

Background
----------
P25 trunked traffic is wildly bursty per-talkgroup: dispatch may be quiet
for an hour, then 12 calls fly across a single TG in 15 minutes when a
real incident lands. That signal *is* the alert — you don't need keyword
matching to surface it.

We model each TG's call rate as a Poisson process with a per-TG mean
``λ_TG = calls per 15min``. The classic Poisson z-score test
``(current - λ) / sqrt(λ)`` flags when current activity exceeds 3 sigma.

We keep the baseline as a 7-day EMA so it adapts to long-term trends
(e.g. a TG goes from "quiet residential" to "actively patrolled") but
isn't fooled by a single spike — α=0.05/day means the baseline takes
~3 weeks to forget a one-day anomaly.

Public API
----------
* :class:`BurstDetector` — main entry point. Pass a Path for persistence
  (``~/scanpi/op25_anomaly_baseline.json`` by default).
* :meth:`BurstDetector.add_call(tgid, ts)` — record a finalized call.
* :meth:`BurstDetector.check_burst(tgid)` — returns ``{tgid, current_15min,
  baseline_15min, severity}`` if a burst is in progress, else ``None``.
* :meth:`BurstDetector.prune_old(now)` — drop TGs idle for 30 days.

Thresholds (deliberately conservative — false alarms train users to
ignore the panel):
* ``current > baseline + 3·sqrt(baseline)`` (3-sigma over Poisson noise)
* ``baseline > 0.2``                       (skip 0-history spurious flags)
* ``current_15min >= 5``                   (skip micro-bursts under 5 calls)

Severity is ``"warning"`` for z ∈ [3, 6) and ``"high"`` for z ≥ 6.

Persistence
-----------
State is written atomically (write-temp + os.replace) on every
``add_call`` flush so a kill -9 doesn't corrupt the file. Re-loading
on startup means the baseline survives restarts — but the per-TG sliding
15-min window only holds in-process state (it's small and rebuilt
quickly from live traffic).
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)


# Tunables — exported so tests can monkeypatch without re-importing module.
WINDOW_SECONDS: int = 15 * 60        # sliding count window
BASELINE_HALFLIFE_DAYS: float = 14.0  # ~half-weight after 2 weeks
# α = 1 - exp(ln(0.5) / halflife_days). With halflife=14d this gives
# α ≈ 0.0488/day — matches the spec's "α=0.05/day decay" cleanly.
BASELINE_ALPHA_PER_DAY: float = 1.0 - math.exp(math.log(0.5) / BASELINE_HALFLIFE_DAYS)
PRUNE_AGE_SECONDS: float = 30 * 86400
MIN_BASELINE_FOR_FLAG: float = 0.2
MIN_CURRENT_FOR_FLAG: int = 5
Z_SEVERITY_HIGH: float = 6.0
Z_SEVERITY_WARNING: float = 3.0


@dataclass
class _TGState:
    """Per-tgid running state."""

    # Sliding 15-min window: timestamps of recent calls. Trimmed lazily
    # in _trim() on every read/write. A deque is O(1) on both ends.
    recent_ts: deque[float] = field(default_factory=deque)
    # EMA estimate of "expected calls per WINDOW_SECONDS". Updated when
    # add_call lands (incremental); the time-decay step ages the previous
    # value before mixing.
    baseline_15min: float = 0.0
    # Last time `baseline_15min` was updated (for time-decay). Distinct
    # from `last_call_ts` because a prune sweep also rewrites baseline.
    baseline_updated_ts: float = 0.0
    last_call_ts: float = 0.0

    def to_dict(self) -> dict:
        return {
            "baseline_15min": self.baseline_15min,
            "baseline_updated_ts": self.baseline_updated_ts,
            "last_call_ts": self.last_call_ts,
            # recent_ts is rebuilt from live traffic — no need to persist.
        }

    @classmethod
    def from_dict(cls, d: dict) -> "_TGState":
        return cls(
            recent_ts=deque(),
            baseline_15min=float(d.get("baseline_15min", 0.0) or 0.0),
            baseline_updated_ts=float(d.get("baseline_updated_ts", 0.0) or 0.0),
            last_call_ts=float(d.get("last_call_ts", 0.0) or 0.0),
        )


class BurstDetector:
    """Per-tgid Poisson burst detector with EMA baseline + JSON persistence.

    Thread-safe — a single lock serializes add_call / check_burst / prune
    / save. The cost is negligible (deque + 2 arithmetic ops per call).
    """

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        autoload: bool = True,
    ):
        self._lock = threading.Lock()
        self._tgs: dict[int, _TGState] = {}
        self._state_path: Path | None = (
            Path(state_path) if state_path is not None else None
        )
        if autoload and self._state_path is not None:
            self.load()

    # ------------------------------------------------------------ state ops

    def add_call(self, tgid: int, ts: float) -> None:
        """Record a call event on ``tgid`` at ``ts`` (unix seconds).

        Updates the sliding-window count. The baseline EMA is updated
        lazily on window boundaries (see :meth:`_evolve_baseline_locked`)
        rather than per-call — otherwise a single-event burst would
        ratchet the baseline up artifically as add_call fires 100 times
        in a minute.
        """
        try:
            tg_int = int(tgid)
            ts_f = float(ts)
        except (TypeError, ValueError):
            log.debug("add_call: bad tgid=%r ts=%r", tgid, ts)
            return
        with self._lock:
            state = self._tgs.get(tg_int)
            if state is None:
                state = _TGState()
                state.baseline_updated_ts = ts_f
                self._tgs[tg_int] = state
            # Append + trim window.
            state.recent_ts.append(ts_f)
            self._trim_locked(state, ts_f)
            # Evolve baseline if we've crossed at least one WINDOW boundary
            # since last update — keeps the EMA cleanly "one sample per
            # window" instead of "one sample per call".
            self._evolve_baseline_locked(state, ts_f)
            state.last_call_ts = ts_f
        # Save outside the lock — file I/O shouldn't block other TGs.
        self._save_best_effort()

    def check_burst(self, tgid: int) -> dict | None:
        """Return burst payload if ``tgid`` is currently over threshold.

        Returns ``None`` for: unknown tgid, baseline below MIN_BASELINE_FOR_FLAG,
        current count below MIN_CURRENT_FOR_FLAG, or z-score under
        Z_SEVERITY_WARNING.
        """
        try:
            tg_int = int(tgid)
        except (TypeError, ValueError):
            return None
        with self._lock:
            state = self._tgs.get(tg_int)
            if state is None:
                return None
            # Trim to "now" before counting — otherwise check_burst right
            # after add_call would see a stale window when called minutes
            # later.
            now = max(time.time(), state.last_call_ts)
            self._trim_locked(state, now)
            current = len(state.recent_ts)
            baseline = state.baseline_15min
            # Three gating predicates per the spec:
            if baseline <= MIN_BASELINE_FOR_FLAG:
                return None
            if current < MIN_CURRENT_FOR_FLAG:
                return None
            sigma = math.sqrt(baseline)
            # +3 sigma is the warning threshold.
            if current <= baseline + Z_SEVERITY_WARNING * sigma:
                return None
            z = (current - baseline) / sigma if sigma > 0 else 0.0
            severity = "high" if z >= Z_SEVERITY_HIGH else "warning"
            return {
                "tgid": tg_int,
                "current_15min": current,
                "baseline_15min": round(baseline, 3),
                "severity": severity,
                "z_score": round(z, 2),
            }

    def prune_old(self, now: float | None = None) -> int:
        """Drop TGs with no activity in ``PRUNE_AGE_SECONDS``.

        Called periodically (e.g. from a daily cron-like task) to keep
        the JSON file from growing unboundedly. Returns the number of
        TGs dropped.
        """
        cutoff = (float(now) if now is not None else time.time()) - PRUNE_AGE_SECONDS
        dropped = 0
        with self._lock:
            stale = [tg for tg, s in self._tgs.items()
                     if s.last_call_ts < cutoff]
            for tg in stale:
                del self._tgs[tg]
                dropped += 1
        if dropped:
            self._save_best_effort()
        return dropped

    # ---------------------------------------------------------- persistence

    def save(self) -> None:
        """Persist baseline state to ``state_path`` atomically.

        Atomic write (temp + rename) so a crash mid-write doesn't leave
        a half-written JSON file that load() would reject.
        """
        if self._state_path is None:
            return
        path = self._state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            payload = {
                "version": 1,
                "saved_at": time.time(),
                "tgs": {str(tg): s.to_dict() for tg, s in self._tgs.items()},
            }
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, separators=(",", ":"))
            os.replace(tmp, path)
        except Exception:
            log.exception("anomaly state save failed (path=%s)", path)
            # best-effort: leave tmp file for debugging; don't try to clean
            # up because cleanup itself could fail.

    def load(self) -> None:
        """Load baseline state from ``state_path``. Best-effort — a missing
        or malformed file leaves the detector empty (cold start)."""
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception:
            log.warning("anomaly state load failed (path=%s); cold start",
                        self._state_path, exc_info=True)
            return
        tgs = payload.get("tgs") or {}
        loaded: dict[int, _TGState] = {}
        for tg_str, d in tgs.items():
            try:
                loaded[int(tg_str)] = _TGState.from_dict(d)
            except Exception:
                log.debug("skip malformed tg entry %r", tg_str, exc_info=True)
        with self._lock:
            self._tgs = loaded

    def _save_best_effort(self) -> None:
        """Wrapper around save() that never raises. Used in hot paths."""
        try:
            self.save()
        except Exception:
            log.exception("anomaly save_best_effort failed")

    # -------------------------------------------------------------- helpers

    def _trim_locked(self, state: _TGState, now: float) -> None:
        """Drop window entries older than ``now - WINDOW_SECONDS``."""
        cutoff = now - WINDOW_SECONDS
        while state.recent_ts and state.recent_ts[0] < cutoff:
            state.recent_ts.popleft()

    def _evolve_baseline_locked(self, state: _TGState, now: float) -> None:
        """Update the EMA baseline if at least one WINDOW has elapsed.

        Two-step process:
        1. Decay the previous baseline exponentially by elapsed days.
           Pure ``b *= (1 - α)^days`` — an idle TG relaxes back toward 0
           without a separate sweep job.
        2. If a full WINDOW has elapsed since last mix, sample the current
           window count and mix it in with per-window α. This gives one
           sample per window, matching the spec's "EMA of 15-min counts".

        The "one sample per window" gate is important: without it, 100
        calls in a minute would mix 100 times and ratchet the baseline up
        to the burst level itself (defeating burst detection).
        """
        if state.baseline_updated_ts <= 0:
            state.baseline_updated_ts = now
            return
        elapsed_s = max(0.0, now - state.baseline_updated_ts)
        if elapsed_s <= 0:
            return
        # Step 1: pure time-decay (always applied).
        days = elapsed_s / 86400.0
        state.baseline_15min *= math.pow(1.0 - BASELINE_ALPHA_PER_DAY, days)
        # Step 2: if we've crossed at least one window, mix in current count
        # with per-window α. Multiple windows since last update → mix one
        # sample per window (caps at ~ a day's worth to avoid pathological
        # gaps after a long downtime).
        if elapsed_s >= WINDOW_SECONDS:
            windows = min(96, int(elapsed_s / WINDOW_SECONDS))
            current = len(state.recent_ts)
            per_window_alpha = (
                1.0 - math.exp(math.log(1.0 - BASELINE_ALPHA_PER_DAY)
                               * (WINDOW_SECONDS / 86400.0))
            )
            for _ in range(windows):
                state.baseline_15min = (
                    (1.0 - per_window_alpha) * state.baseline_15min
                    + per_window_alpha * current
                )
        state.baseline_updated_ts = now

    # ------------------------------------------------------------- inspect

    def snapshot(self) -> dict:
        """Read-only view for the dashboard / health endpoints."""
        with self._lock:
            return {
                "tg_count": len(self._tgs),
                "tgs": {
                    str(tg): {
                        "baseline_15min": round(s.baseline_15min, 3),
                        "current_15min": len(s.recent_ts),
                        "last_call_ts": s.last_call_ts,
                    }
                    for tg, s in self._tgs.items()
                },
            }
