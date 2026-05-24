"""Unit tests for scanpi._call_grouping.group_calls.

Covers the cases enumerated in the agent contract:

  * empty list
  * single call
  * 3 calls same TG within window  -> one group of 3
  * 2 calls different TG           -> two groups of 1
  * 3 calls same TG but 60 s apart -> three groups of 1 (gap > window)
  * 5 calls alternating TGs        -> five groups of 1 (no run length > 1)

Run with:  python -m pytest src/scanpi/test_call_grouping.py -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
SRC_ROOT = HERE.parents[1]  # ...\src
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from scanpi._call_grouping import group_calls  # noqa: E402


def _call(tool: str, tg: str, ts: float, dur: float = 5.0, tx: str = "") -> dict:
    """Tiny helper to keep the table-style test bodies readable."""
    return {
        "id": f"{tool}-{tg}-{ts}",
        "tool": tool,
        "tg_name": tg,
        "start_ts": ts,
        "duration_s": dur,
        "transcript": tx,
    }


class GroupCallsTests(unittest.TestCase):
    """Covers each contract case as its own test for clean failure traces."""

    def test_empty_list_returns_empty(self):
        self.assertEqual(group_calls([]), [])

    def test_single_call_returns_single_group(self):
        items = [_call("op25", "Norwich PD Disp", 1000.0, dur=4.0, tx="hi")]
        groups = group_calls(items)
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g["kind"], "single")
        self.assertEqual(g["count"], 1)
        self.assertEqual(g["tg_name"], "Norwich PD Disp")
        self.assertEqual(g["duration_s"], 4.0)
        self.assertEqual(g["transcript"], "hi")
        self.assertEqual(g["calls"], items)

    def test_three_same_tg_within_window_groups(self):
        # gaps: 10 s, 10 s — both well under 30 s default window
        items = [
            _call("op25", "Groton FD", 1000.0, dur=3.0, tx="engine 3 responding"),
            _call("op25", "Groton FD", 1010.0, dur=4.0, tx="copy on the address"),
            _call("op25", "Groton FD", 1020.0, dur=2.0, tx="on scene"),
        ]
        groups = group_calls(items)
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g["kind"], "conversation")
        self.assertEqual(g["count"], 3)
        self.assertEqual(g["duration_s"], 9.0)
        self.assertEqual(
            g["transcript"],
            "engine 3 responding … copy on the address … on scene",
        )
        # Original call order preserved inside the group so the inline-expand
        # view in the browser can show each clip in the order recorded.
        self.assertEqual([c["id"] for c in g["calls"]], [it["id"] for it in items])

    def test_two_different_tg_do_not_group(self):
        items = [
            _call("op25", "Norwich PD Disp", 1000.0, dur=3.0),
            _call("op25", "Norwich FD",      1005.0, dur=3.0),
        ]
        groups = group_calls(items)
        self.assertEqual(len(groups), 2)
        self.assertEqual([g["count"] for g in groups], [1, 1])
        self.assertEqual([g["kind"] for g in groups], ["single", "single"])

    def test_three_same_tg_outside_window_do_not_group(self):
        # gaps: 60 s, 60 s — both exceed 30 s window
        items = [
            _call("op25", "Mystic EMS", 1000.0, dur=2.0),
            _call("op25", "Mystic EMS", 1060.0, dur=2.0),
            _call("op25", "Mystic EMS", 1120.0, dur=2.0),
        ]
        groups = group_calls(items)
        self.assertEqual(len(groups), 3)
        self.assertTrue(all(g["count"] == 1 for g in groups))

    def test_five_alternating_tgs_do_not_group(self):
        items = [
            _call("op25", "Police", 1000.0),
            _call("op25", "Fire",   1005.0),
            _call("op25", "Police", 1010.0),
            _call("op25", "Fire",   1015.0),
            _call("op25", "Police", 1020.0),
        ]
        groups = group_calls(items)
        self.assertEqual(len(groups), 5)
        self.assertTrue(all(g["count"] == 1 for g in groups))

    # ----- a couple of extra cases that came up while writing the helper -----

    def test_different_tools_same_tg_do_not_group(self):
        """A GMRS channel named "PD" and an OP25 TG named "PD" are unrelated."""
        items = [
            _call("op25", "PD", 1000.0),
            _call("gmrs", "PD", 1005.0),
        ]
        groups = group_calls(items)
        self.assertEqual(len(groups), 2)

    def test_window_boundary_inclusive(self):
        """A gap exactly == window_s still counts as same conversation."""
        items = [
            _call("op25", "TAC1", 1000.0),
            _call("op25", "TAC1", 1030.0),  # exactly 30 s later
        ]
        groups = group_calls(items, window_s=30.0)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["count"], 2)

    def test_mixed_run_then_break_then_run(self):
        items = [
            _call("op25", "TAC1", 1000.0, tx="a"),
            _call("op25", "TAC1", 1010.0, tx="b"),       # joins
            _call("op25", "TAC2", 1015.0, tx="c"),       # breaks
            _call("op25", "TAC2", 1020.0, tx="d"),       # joins (TAC2)
            _call("op25", "TAC2", 1100.0, tx="e"),       # 80 s gap — new group
        ]
        groups = group_calls(items)
        self.assertEqual([g["count"] for g in groups], [2, 2, 1])
        self.assertEqual(groups[0]["transcript"], "a … b")
        self.assertEqual(groups[1]["transcript"], "c … d")

    def test_missing_duration_keeps_other_durations(self):
        items = [
            _call("op25", "TAC1", 1000.0, dur=3.0),
            _call("op25", "TAC1", 1010.0, dur=None),  # type: ignore[arg-type]
            _call("op25", "TAC1", 1020.0, dur=2.0),
        ]
        groups = group_calls(items)
        self.assertEqual(len(groups), 1)
        # Missing duration contributes 0; the rest sum normally.
        self.assertEqual(groups[0]["duration_s"], 5.0)


if __name__ == "__main__":
    unittest.main()
