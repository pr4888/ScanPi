"""Unit tests for the OP25 per-TG priority join — the `priority` field that
flows through ``/tools/op25/api/recent`` (and ``/live`` for active calls).

Background: the boatbod talkgroups TSV has a priority column (1=dispatch,
2=tac, 3=interop, 4=service/utility) we never used. scanpi-v3 now joins it
into the live API so the dashboard can sort + interrupt by urgency.

Run:    python -m pytest src/scanpi/tools/op25/test_priority.py -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock


# Make `scanpi.tools.op25` importable when run as a script.
HERE = Path(__file__).resolve()
SRC_ROOT = HERE.parents[3]   # ...\src
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


def _make_tool_with_db():
    """Build an OP25Tool against a temp DB, no bridge, with synthetic
    talkgroups. Returns (tool, tmpdir) — caller is responsible for keeping
    the TemporaryDirectory alive for the lifetime of the tool's DB connection.
    """
    from scanpi.tools.op25 import OP25Tool
    tmp = tempfile.TemporaryDirectory()
    tool = OP25Tool(config={
        "data_dir": tmp.name,
        # OP25 dir doesn't need to exist for these tests — we never call
        # start(); we only exercise the API helpers + DB.
        "op25_dir": str(Path(tmp.name) / "op25-fake"),
    })
    # Hand-seed the talkgroups table so we don't need a TSV on disk.
    tool._talkgroups = {
        151: {"tgid": 151, "name": "CSP Troop D Dispatch",
              "category": "police", "priority": 1},
        152: {"tgid": 152, "name": "CSP Troop D Tac 1",
              "category": "police", "priority": 2},
        153: {"tgid": 153, "name": "CSP Interop",
              "category": "other", "priority": 3},
        201: {"tgid": 201, "name": "Service / Utility",
              "category": "utility", "priority": 4},
        # 999 missing from talkgroups intentionally — exercises the default.
    }
    return tool, tmp


# --- _priority_for / _attach_priority ----------------------------------------


class PriorityHelperTests(unittest.TestCase):
    def setUp(self):
        self.tool, self._tmp = _make_tool_with_db()

    def tearDown(self):
        self.tool._db.close()
        self._tmp.cleanup()

    def test_priority_for_known_tg(self):
        self.assertEqual(self.tool._priority_for(151), 1)
        self.assertEqual(self.tool._priority_for(152), 2)
        self.assertEqual(self.tool._priority_for(153), 3)
        self.assertEqual(self.tool._priority_for(201), 4)

    def test_priority_for_unknown_tg_defaults_to_5(self):
        self.assertEqual(self.tool._priority_for(999), 5)
        self.assertEqual(self.tool._priority_for(None), 5)

    def test_priority_for_handles_bad_input(self):
        # tgid that isn't an int (defensive — e.g., a stale dict key).
        self.assertEqual(self.tool._priority_for("abc"), 5)

    def test_priority_for_with_missing_priority_field(self):
        self.tool._talkgroups[111] = {"tgid": 111, "name": "no-prio-tg",
                                       "category": "other"}  # no 'priority'
        self.assertEqual(self.tool._priority_for(111), 5)

    def test_priority_for_with_priority_zero_defaults_to_5(self):
        # In boatbod TSVs priority "0" or absent both mean "no priority set".
        self.tool._talkgroups[112] = {"tgid": 112, "name": "zero-prio",
                                       "category": "other", "priority": 0}
        self.assertEqual(self.tool._priority_for(112), 5)

    def test_attach_priority_decorates_each_call(self):
        calls = [
            {"id": 1, "tgid": 151, "tg_name": "Dispatch"},
            {"id": 2, "tgid": 201, "tg_name": "Util"},
            {"id": 3, "tgid": 999, "tg_name": "Unknown"},
        ]
        out = self.tool._attach_priority(calls)
        self.assertEqual([c["priority"] for c in out], [1, 4, 5])

    def test_attach_priority_returns_same_list_reference(self):
        # The method mutates in place — useful for clarity that callers don't
        # need to re-assign.
        calls = [{"id": 1, "tgid": 151}]
        out = self.tool._attach_priority(calls)
        self.assertIs(out, calls)


# --- /recent endpoint full-stack flow ----------------------------------------


class RecentEndpointTests(unittest.TestCase):
    """Insert calls into the real DB, hit the /recent route via FastAPI, and
    verify each row carries the right ``priority`` value."""

    @classmethod
    def setUpClass(cls):
        try:
            from fastapi.testclient import TestClient   # noqa: F401
        except Exception:
            raise unittest.SkipTest("fastapi[test] not installed")

    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        self.tool, self._tmp = _make_tool_with_db()
        # Seed three closed calls — one per priority band, varying ages.
        self.tool._db.conn.execute(
            "INSERT INTO p25_calls (tgid, tg_name, category, rid, freq_mhz, "
            "start_ts, end_ts, duration_s) VALUES "
            "(151,'CSP Troop D Dispatch','police',1,851.0, 1000.0, 1001.0, 1.0),"
            "(201,'Service / Utility','utility',2,852.0, 1010.0, 1011.0, 1.0),"
            "(999,'Unknown',NULL,3,853.0, 1020.0, 1021.0, 1.0)"
        )
        app = FastAPI()
        router = self.tool.api_router()
        app.include_router(router, prefix="/tools/op25/api")
        self.client = TestClient(app)

    def tearDown(self):
        self.tool._db.close()
        self._tmp.cleanup()

    def test_recent_includes_priority_field(self):
        r = self.client.get("/tools/op25/api/recent?limit=10")
        self.assertEqual(r.status_code, 200)
        calls = r.json()["calls"]
        self.assertEqual(len(calls), 3)
        # Calls come back newest-first per the DB recent() helper. So the order
        # by ts is 999, 201, 151 (newest first).
        by_tgid = {c["tgid"]: c for c in calls}
        self.assertEqual(by_tgid[151]["priority"], 1)
        self.assertEqual(by_tgid[201]["priority"], 4)
        self.assertEqual(by_tgid[999]["priority"], 5)

    def test_recent_per_tgid_query_also_carries_priority(self):
        r = self.client.get("/tools/op25/api/recent?tgid=151&limit=5")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["tgid"], 151)
        self.assertEqual(len(body["calls"]), 1)
        self.assertEqual(body["calls"][0]["priority"], 1)

    def test_live_endpoint_decorates_active_calls(self):
        """Active calls (in-flight, no DB row yet) should also surface their
        priority so the now-receiving panel can shade by urgency."""
        # Fake a bridge.snapshot() — we never start a real OP25 process.
        fake_bridge = MagicMock()
        fake_bridge.snapshot.return_value = {
            "running": True,
            "pid": 1234,
            "started_at": 0.0,
            "cc_freq_mhz": 773.93125,
            "cc_hunting": False,
            "cc_history_5m": [],
            "active_calls": [
                {"tgid": 151, "rid": 1, "freq_mhz": 851.0,
                 "start_ts": 1.0, "elapsed_s": 0.1},
                {"tgid": 999, "rid": 2, "freq_mhz": 853.0,
                 "start_ts": 2.0, "elapsed_s": 0.2},
            ],
            "restart_count": 0,
        }
        self.tool._bridge = fake_bridge
        r = self.client.get("/tools/op25/api/live")
        self.assertEqual(r.status_code, 200)
        active = r.json()["active_calls"]
        by_tgid = {c["tgid"]: c for c in active}
        self.assertEqual(by_tgid[151]["priority"], 1)
        self.assertEqual(by_tgid[999]["priority"], 5)


if __name__ == "__main__":
    unittest.main()
