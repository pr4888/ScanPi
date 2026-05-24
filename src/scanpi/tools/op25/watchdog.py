"""OP25 status watchdog — pure functions, no SDR / fastapi / db dependencies.

Kept in its own module so the tests can import it without dragging fastapi or
the bridge in.  The OP25Tool re-exports these names from __init__.py so
existing call sites and tests that imported from ``scanpi.tools.op25`` keep
working.
"""
from __future__ import annotations

import datetime as _dt


def silence_threshold_s(now_local: _dt.datetime) -> float:
    """Return the max acceptable silence (no call) for the given local time.

    Real CSWN dispatch traffic is bursty with 20+ min lulls overnight and on
    weekends — so the 15min "no calls" threshold only makes sense during the
    active dispatch day.

    Rules:
      - day (08:00-22:00 any day): 15 min
      - weekend night (Fri 22:00 - Sun 22:00, between 22:00 and 06:00): 60 min
      - weekday night (22:00-06:00): 30 min
    """
    hour = now_local.hour
    weekday = now_local.weekday()  # Mon=0..Sun=6

    is_night = (hour >= 22) or (hour < 6)
    if not is_night:
        return 15 * 60.0  # day window — 15m

    # Weekend night = the night belongs to Fri/Sat/Sun in local terms.
    # 22:00 Fri night and 02:00 Sat early morning both count as "weekend".
    # weekday at hour >= 22: that night belongs to that weekday's evening.
    # weekday at hour <  6:  that night belongs to the previous day's evening.
    if hour >= 22:
        evening_day = weekday
    else:
        evening_day = (weekday - 1) % 7
    # Fri evening = 4, Sat evening = 5, Sun evening = 6 — weekend bucket.
    is_weekend_night = evening_day in (4, 5, 6)
    return 60 * 60.0 if is_weekend_night else 30 * 60.0


def evaluate_watchdog(
    *,
    now_ts: float,
    last_call_ts: float | None,
    started_at: float | None,
    cc_hunting: bool,
    local_tz: _dt.tzinfo | None = None,
) -> tuple[bool, str]:
    """Decide if the OP25 decoder looks unhealthy due to silence.

    Returns ``(healthy, message_suffix)``. ``message_suffix`` is ``""`` when
    fine, and a `` · ...`` snippet to append to the status message otherwise.

    Rules:
      * Always healthy when a call just landed (last_call_ts within the
        time-of-day threshold). This means the next call after a false-trip
        clears immediately — no second status() needed.
      * Below the threshold → fine.
      * Above the threshold BUT the bridge is not currently hunting for a
        control channel → fine (real silence on a settled CC).
      * Above the threshold AND hunting → unhealthy.
      * Still within first 15 min of decoder warmup → fine regardless.
    """
    if started_at is None or now_ts - started_at < 15 * 60.0:
        return True, ""

    if local_tz is not None:
        now_local = _dt.datetime.fromtimestamp(now_ts, tz=local_tz)
    else:
        now_local = _dt.datetime.fromtimestamp(now_ts)

    threshold = silence_threshold_s(now_local)
    silence = (now_ts - last_call_ts) if last_call_ts else (now_ts - started_at)

    if silence <= threshold:
        return True, ""

    if not cc_hunting:
        # Settled on a CC, just radio-silent. Surface it as info, not error.
        mins = int(silence // 60)
        return True, f" · quiet {mins}m (CC locked)"

    mins = int(silence // 60)
    return False, f" · ⚠ no calls in {mins}m + CC hunting (check signal?)"
