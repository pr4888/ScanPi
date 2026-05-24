"""Unit tests for the OP25 burst detector — pure-Poisson logic, no I/O
beyond an optional JSON state file (tests use tmp_path).

The module is loaded by file path (NOT ``from scanpi.tools.op25 import
anomaly``) so the test suite runs in environments where fastapi isn't
installed — the OP25 package __init__ imports fastapi.

Run:  python -m pytest src/scanpi/tools/op25/test_anomaly.py -v
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest


# ---- module loader (file-path) ----------------------------------------------

# Register the module in sys.modules BEFORE exec — @dataclass walks
# sys.modules to resolve class.__module__ at decoration time, and an
# absent entry crashes during collection with a confusing AttributeError.
_HERE = Path(__file__).resolve()
_MODNAME = "scanpi_op25_anomaly"
_SPEC = importlib.util.spec_from_file_location(
    _MODNAME, _HERE.parent / "anomaly.py"
)
assert _SPEC is not None and _SPEC.loader is not None
_anomaly = importlib.util.module_from_spec(_SPEC)
sys.modules[_MODNAME] = _anomaly
_SPEC.loader.exec_module(_anomaly)
BurstDetector = _anomaly.BurstDetector
WINDOW_SECONDS = _anomaly.WINDOW_SECONDS


# ---- helpers ----------------------------------------------------------------


def _seed_baseline(det: BurstDetector, tgid: int, baseline: float,
                   *, last_call_ts: float | None = None) -> None:
    """Seed a TG's EMA baseline directly so tests don't need to simulate
    a real 7-day warm-up. This is the only test seam — production code
    only ever reads baseline via the public API."""
    if last_call_ts is None:
        last_call_ts = time.time()
    with det._lock:
        state = det._tgs.setdefault(tgid, _anomaly._TGState())
        state.baseline_15min = baseline
        state.baseline_updated_ts = last_call_ts
        state.last_call_ts = last_call_ts


# ---- tests ------------------------------------------------------------------


def test_cold_start_does_not_flag(tmp_path):
    """Brand-new TG with no baseline must not flag — even at 100 calls.
    Baseline below MIN_BASELINE_FOR_FLAG gates everything else off."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    for i in range(100):
        det.add_call(12345, now + i)  # rapid-fire burst
    assert det.check_burst(12345) is None, (
        "Cold-start TG should not flag — baseline still ~0"
    )


def test_established_baseline_at_2_per_window_then_8_flags_warning(tmp_path):
    """Baseline 2 cpm → current 8 should flag 'warning' (z ≈ 4.2)."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    _seed_baseline(det, 12345, baseline=2.0, last_call_ts=now)
    # Inject 8 calls in the last 15 minutes — quick add to fill window.
    # add_call also evolves baseline (slightly), so we use spaced times
    # that all stay inside WINDOW_SECONDS.
    for i in range(8):
        det.add_call(12345, now + i * 30)  # 8 calls within 4 min
    res = det.check_burst(12345)
    assert res is not None, "burst should flag with current=8, baseline≈2"
    assert res["tgid"] == 12345
    assert res["current_15min"] == 8
    # Baseline drifted slightly upward during add_call mixing, but should
    # still be well under the current; check the threshold not exact value.
    assert res["baseline_15min"] < 8
    assert res["severity"] == "warning"  # z ≈ 4-5, below "high"
    assert res["z_score"] >= 3.0


def test_established_baseline_at_2_per_window_then_15_flags_high(tmp_path):
    """Baseline 2 cpm → current 15 → z ≈ 9 → 'high'."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    _seed_baseline(det, 12345, baseline=2.0, last_call_ts=now)
    for i in range(15):
        det.add_call(12345, now + i * 30)
    res = det.check_burst(12345)
    assert res is not None
    assert res["current_15min"] == 15
    assert res["severity"] == "high"
    assert res["z_score"] >= 6.0


def test_baseline_zero_never_flags(tmp_path):
    """Spec: baseline > 0.2 required. Exactly 0.0 must NOT flag, even
    with 50 calls — protects against the cold-start firehose."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    _seed_baseline(det, 7, baseline=0.0, last_call_ts=now)
    for i in range(50):
        det.add_call(7, now + i)
    # Reset baseline AFTER add_call evolved it — we want to test the
    # "baseline truly 0" branch.
    with det._lock:
        det._tgs[7].baseline_15min = 0.0
    assert det.check_burst(7) is None


def test_baseline_below_min_threshold_does_not_flag(tmp_path):
    """Baseline 0.2 is the floor — values <= 0.2 must not flag."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    _seed_baseline(det, 1, baseline=0.15, last_call_ts=now)
    for i in range(10):
        det.add_call(1, now + i)
    with det._lock:
        det._tgs[1].baseline_15min = 0.15  # pin under threshold
    assert det.check_burst(1) is None


def test_micro_burst_under_5_calls_does_not_flag(tmp_path):
    """Current < 5 short-circuits regardless of z-score (avoids 'baseline=0.3,
    current=2' being a 3-sigma 'burst' that's actually nothing happening)."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    _seed_baseline(det, 99, baseline=0.5, last_call_ts=now)
    # Only 4 calls — under the MIN_CURRENT_FOR_FLAG=5 floor.
    for i in range(4):
        det.add_call(99, now + i * 30)
    with det._lock:
        det._tgs[99].baseline_15min = 0.5  # pin baseline post-add
    res = det.check_burst(99)
    assert res is None, "4 calls is below MIN_CURRENT_FOR_FLAG floor"


def test_prune_old_drops_30_day_stale_tgs(tmp_path):
    """``prune_old`` walks the table and removes TGs whose last_call_ts is
    older than PRUNE_AGE_SECONDS (default 30 days)."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    # Three TGs: one fresh, one borderline (29d ago — keep), one stale (31d).
    det.add_call(100, now - 29 * 86400)        # keep (29 days)
    det.add_call(200, now - 31 * 86400)        # drop (31 days)
    det.add_call(300, now - 5)                 # keep (fresh)
    snap_before = det.snapshot()
    assert snap_before["tg_count"] == 3
    dropped = det.prune_old(now=now)
    assert dropped == 1, f"expected 1 drop, got {dropped}"
    snap_after = det.snapshot()
    assert set(snap_after["tgs"].keys()) == {"100", "300"}


def test_prune_old_no_op_when_empty(tmp_path):
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    assert det.prune_old(time.time()) == 0


def test_persistence_roundtrip(tmp_path):
    """Write baseline + reload → counts match. Persistence is what
    keeps the detector useful across pi reboots."""
    path = tmp_path / "anomaly.json"
    det = BurstDetector(state_path=path, autoload=False)
    now = time.time()
    # Build up some realistic state.
    _seed_baseline(det, 12345, baseline=4.7, last_call_ts=now)
    _seed_baseline(det, 67890, baseline=1.2, last_call_ts=now - 60)
    det.save()
    assert path.exists(), "save() should write the JSON file"

    # Sanity-check the on-disk shape.
    raw = json.loads(path.read_text())
    assert raw["version"] == 1
    assert set(raw["tgs"].keys()) == {"12345", "67890"}
    assert raw["tgs"]["12345"]["baseline_15min"] == pytest.approx(4.7)

    # Reload into a fresh detector → baseline survives.
    reloaded = BurstDetector(state_path=path, autoload=True)
    snap = reloaded.snapshot()
    assert snap["tg_count"] == 2
    assert snap["tgs"]["12345"]["baseline_15min"] == pytest.approx(4.7)
    assert snap["tgs"]["67890"]["baseline_15min"] == pytest.approx(1.2)
    # check_burst on the reloaded detector must work without re-priming.
    # (Need to feed it current-window calls; baseline alone won't flag.)
    # With baseline=4.7, 3-sigma threshold = 4.7 + 3*sqrt(4.7) ≈ 11.2,
    # so we need at least 12 fresh calls to push the z-score over.
    for i in range(15):
        reloaded.add_call(12345, time.time() + i * 30)
    res = reloaded.check_burst(12345)
    assert res is not None
    assert res["current_15min"] == 15


def test_persistence_atomic_write_no_partial_file(tmp_path):
    """save() uses temp + rename so an interrupted write doesn't leave a
    corrupt JSON. Confirm: after save() there's NO `.tmp` file lingering."""
    path = tmp_path / "anomaly.json"
    det = BurstDetector(state_path=path, autoload=False)
    det.add_call(1, time.time())
    det.save()
    assert path.exists()
    assert not (path.with_suffix(path.suffix + ".tmp")).exists()


def test_load_missing_file_is_cold_start(tmp_path):
    """Constructor on a missing JSON path must not raise — just start empty."""
    path = tmp_path / "nope.json"
    det = BurstDetector(state_path=path, autoload=True)
    assert det.snapshot()["tg_count"] == 0


def test_load_corrupt_file_falls_back_to_cold_start(tmp_path):
    """Malformed JSON → log + continue. We don't want a single bad file
    bringing the detector down for everyone."""
    path = tmp_path / "anomaly.json"
    path.write_text("{this isn't json")
    det = BurstDetector(state_path=path, autoload=True)
    assert det.snapshot()["tg_count"] == 0
    # ...and still functional.
    det.add_call(99, time.time())
    assert 99 in det._tgs


def test_add_call_handles_bad_inputs_gracefully(tmp_path):
    """Bad tgid / ts must not crash — we're in a hot path off the bridge
    callback, and a stray malformed line shouldn't kill the detector."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    det.add_call("not-int", 1.0)       # type: ignore[arg-type]
    det.add_call(1, "not-float")       # type: ignore[arg-type]
    det.add_call(None, None)           # type: ignore[arg-type]
    assert det.snapshot()["tg_count"] == 0


def test_sliding_window_trims_old_calls(tmp_path):
    """A call older than WINDOW_SECONDS must not count toward current_15min.

    To verify trimming, we seed a low baseline (so a small burst will
    flag) and inject 6 fresh + 1 old call. If trimming works, the burst
    payload reports current=6, not 7."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    # Inject one OLD call (way outside the window) + a low baseline so
    # the trimmed-window count (6) is enough to cross 3-sigma.
    # baseline=0.5 → threshold = 0.5 + 3*sqrt(0.5) ≈ 2.6 → 6 calls flags.
    det.add_call(42, now - WINDOW_SECONDS - 100)
    _seed_baseline(det, 42, baseline=0.5, last_call_ts=now)
    # Now inject 6 fresh calls so we cross MIN_CURRENT_FOR_FLAG.
    for i in range(6):
        det.add_call(42, now + i * 10)
    res = det.check_burst(42)
    # The old call should NOT count — current_15min should be 6, not 7.
    assert res is not None
    assert res["current_15min"] == 6


def test_check_burst_unknown_tgid_returns_none(tmp_path):
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    assert det.check_burst(99999) is None


def test_save_without_state_path_is_noop(tmp_path):
    """A detector built without a state_path must not blow up on save()."""
    det = BurstDetector(state_path=None, autoload=False)
    det.add_call(1, time.time())
    det.save()  # must not raise


# ---- borderline / regression ------------------------------------------------


def test_z_score_at_exact_warning_threshold_does_not_flag(tmp_path):
    """Spec wording: ``current > baseline + 3·sqrt(baseline)`` (strict >).
    Equal-to-threshold should NOT flag — guards against off-by-one chatter."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    # Baseline=4 → 3-sigma = 6, so threshold = 4 + 6 = 10. Current=10 must NOT flag.
    _seed_baseline(det, 50, baseline=4.0, last_call_ts=now)
    for i in range(10):
        det.add_call(50, now + i * 30)
    with det._lock:
        det._tgs[50].baseline_15min = 4.0
    res = det.check_burst(50)
    assert res is None, f"strictly-equal-to-threshold should not flag (got {res})"


def test_baseline_decays_over_time(tmp_path):
    """An idle TG's baseline must decay toward 0 over weeks. This is what
    keeps the ranker from holding a long-dead 'busy' opinion forever."""
    det = BurstDetector(state_path=tmp_path / "anomaly.json", autoload=False)
    now = time.time()
    # Seed baseline 10, last seen 14 days ago (one halflife).
    _seed_baseline(det, 1, baseline=10.0, last_call_ts=now - 14 * 86400)
    # Adding a current call triggers the decay step; should halve the baseline.
    det.add_call(1, now)
    with det._lock:
        eff_baseline = det._tgs[1].baseline_15min
    # 10.0 → decayed by ~0.5 (the halflife is 14d) → then mixed up slightly
    # by per-window-alpha * current. Should land between 4.5 and 6.5.
    assert 4.5 < eff_baseline < 6.5, (
        f"14-day halflife should roughly halve, got {eff_baseline:.2f}"
    )
