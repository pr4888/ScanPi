"""Unit tests for federation.discovery.

These tests run without a zeroconf install, without a network, and without
the FastAPI loop. The discovery module's zeroconf integration is exercised
in two ways:

  * `_PeerStore` operations and `PeerInfo` dataclass round-trip are tested
    directly (no mocking needed — they're pure Python).
  * Listener callbacks (`add_service` / `update_service` / `remove_service`)
    are exercised with a mock zeroconf ServiceInfo, verifying that we
    upsert into the in-memory store and round-trip PeerInfo correctly.

Run with:  python -m pytest src/scanpi/federation/tests/test_discovery.py -v
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
SRC_ROOT = HERE.parents[3]   # ...\src
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from scanpi.federation import discovery   # noqa: E402
from scanpi.federation.discovery import (   # noqa: E402
    PEER_TTL_S,
    AppMeta,
    PeerInfo,
    _Listener,
    _PeerStore,
    _peer_from_service_info,
)


class PeerInfoRoundTripTests(unittest.TestCase):
    """The PeerInfo dataclass must survive a dict round-trip — this is what
    we'll need when we eventually expose peers over the /api/peers endpoint
    and the recipient deserialises them."""

    def test_to_dict_from_dict(self):
        p = PeerInfo(
            host="scanpi2",
            ip="100.91.90.37",
            port=8080,
            tools=["op25", "gmrs", "alerts"],
            role="pi",
            version="0.4.0",
            dashboard_url="http://scanpi2.local:8080/",
            last_seen=1700_000_000.5,
        )
        d = p.to_dict()
        # Keys we promise the API surface gives.
        self.assertEqual(d["host"], "scanpi2")
        self.assertEqual(d["ip"], "100.91.90.37")
        self.assertEqual(d["port"], 8080)
        self.assertEqual(d["tools"], ["op25", "gmrs", "alerts"])
        self.assertEqual(d["role"], "pi")
        self.assertEqual(d["version"], "0.4.0")
        self.assertEqual(d["dashboard_url"], "http://scanpi2.local:8080/")
        self.assertEqual(d["last_seen"], 1700_000_000.5)

        p2 = PeerInfo.from_dict(d)
        self.assertEqual(p2, p)

    def test_from_dict_tolerates_missing_optional_fields(self):
        p = PeerInfo.from_dict({"host": "minimal", "ip": "10.0.0.5"})
        self.assertEqual(p.host, "minimal")
        self.assertEqual(p.ip, "10.0.0.5")
        self.assertEqual(p.port, discovery.DEFAULT_PORT)
        self.assertEqual(p.tools, [])
        self.assertEqual(p.role, "pi")
        # last_seen defaults to "now-ish".
        self.assertAlmostEqual(p.last_seen, time.time(), delta=2.0)


class PeerStoreTests(unittest.TestCase):

    def test_upsert_replaces(self):
        s = _PeerStore()
        s.upsert(PeerInfo(host="a", ip="1.1.1.1", port=8080))
        s.upsert(PeerInfo(host="a", ip="2.2.2.2", port=8080))
        peers = s.list()
        self.assertEqual(len(peers), 1)
        self.assertEqual(peers[0].ip, "2.2.2.2")

    def test_remove(self):
        s = _PeerStore()
        s.upsert(PeerInfo(host="a", ip="1.1.1.1", port=8080))
        s.remove("a")
        self.assertEqual(s.list(), [])
        # Removing an unknown host is a no-op (no exception).
        s.remove("does-not-exist")

    def test_prune_drops_stale(self):
        s = _PeerStore(ttl_s=60.0)
        now = time.time()
        s.upsert(PeerInfo(host="fresh", ip="1.1.1.1", last_seen=now))
        s.upsert(PeerInfo(host="stale", ip="2.2.2.2", last_seen=now - 3600))
        dropped = s.prune(now=now)
        self.assertEqual(dropped, ["stale"])
        remaining = {p.host for p in s.list()}
        self.assertEqual(remaining, {"fresh"})


class ListenerTests(unittest.TestCase):
    """Exercise the zeroconf listener callbacks with a fake ServiceInfo."""

    def setUp(self):
        self.store = _PeerStore()
        self.zc = mock.MagicMock(name="Zeroconf")
        self.listener = _Listener(self.zc, self.store, own_host="scanpi1")

    def _fake_info(self, host="scanpi2", ip="100.91.90.37", port=8080,
                   tools="op25,gmrs", role="pi", version="0.4.0",
                   dashboard_url="http://scanpi2.local:8080/"):
        info = mock.MagicMock(name="ServiceInfo")
        info.port = port
        info.parsed_addresses.return_value = [ip]
        # python-zeroconf returns TXT props as bytes -> bytes.
        info.properties = {
            b"host": host.encode(),
            b"tools": tools.encode(),
            b"role": role.encode(),
            b"version": version.encode(),
            b"dashboard_url": dashboard_url.encode(),
        }
        return info

    def test_add_service_upserts_peer(self):
        info = self._fake_info()
        self.zc.get_service_info.return_value = info

        self.listener.add_service(self.zc,
                                  discovery.SERVICE_TYPE,
                                  "scanpi2." + discovery.SERVICE_TYPE)
        peers = self.store.list()
        self.assertEqual(len(peers), 1)
        p = peers[0]
        self.assertEqual(p.host, "scanpi2")
        self.assertEqual(p.ip, "100.91.90.37")
        self.assertEqual(p.port, 8080)
        self.assertEqual(p.tools, ["op25", "gmrs"])
        self.assertEqual(p.role, "pi")
        self.assertEqual(p.version, "0.4.0")
        self.assertEqual(p.dashboard_url, "http://scanpi2.local:8080/")

        # Round-trip via PeerInfo.to_dict / from_dict, since that's what
        # the /api/peers endpoint will eventually serialise.
        d = p.to_dict()
        p2 = PeerInfo.from_dict(d)
        self.assertEqual(p2.host, p.host)
        self.assertEqual(p2.tools, p.tools)

    def test_add_service_filters_self(self):
        info = self._fake_info(host="scanpi1")
        self.zc.get_service_info.return_value = info
        self.listener.add_service(self.zc,
                                  discovery.SERVICE_TYPE,
                                  "scanpi1." + discovery.SERVICE_TYPE)
        self.assertEqual(self.store.list(), [])

    def test_update_service_refreshes_last_seen(self):
        info = self._fake_info()
        self.zc.get_service_info.return_value = info
        self.listener.add_service(self.zc,
                                  discovery.SERVICE_TYPE,
                                  "scanpi2." + discovery.SERVICE_TYPE)
        original_ts = self.store.list()[0].last_seen

        # Re-emit with a fresh info; last_seen should advance.
        time.sleep(0.01)
        self.listener.update_service(self.zc,
                                     discovery.SERVICE_TYPE,
                                     "scanpi2." + discovery.SERVICE_TYPE)
        new_ts = self.store.list()[0].last_seen
        self.assertGreater(new_ts, original_ts)

    def test_remove_service_drops_peer(self):
        info = self._fake_info()
        self.zc.get_service_info.return_value = info
        self.listener.add_service(self.zc,
                                  discovery.SERVICE_TYPE,
                                  "scanpi2." + discovery.SERVICE_TYPE)
        self.assertEqual(len(self.store.list()), 1)
        self.listener.remove_service(self.zc,
                                     discovery.SERVICE_TYPE,
                                     "scanpi2." + discovery.SERVICE_TYPE)
        self.assertEqual(self.store.list(), [])

    def test_callback_swallows_exceptions(self):
        # get_service_info blows up — listener must not propagate.
        self.zc.get_service_info.side_effect = RuntimeError("network down")
        self.listener.add_service(self.zc,
                                  discovery.SERVICE_TYPE,
                                  "scanpi2." + discovery.SERVICE_TYPE)
        self.assertEqual(self.store.list(), [])


class PeerFromServiceInfoTests(unittest.TestCase):

    def test_none_info_returns_none(self):
        self.assertIsNone(_peer_from_service_info(None, "x"))

    def test_empty_addresses_uses_fallback(self):
        info = mock.MagicMock()
        info.port = 8080
        info.parsed_addresses.return_value = []
        info.properties = {b"host": b"alice"}
        p = _peer_from_service_info(info, "alice")
        self.assertEqual(p.host, "alice")
        self.assertEqual(p.ip, "")   # no usable address

    def test_uses_fallback_host_when_no_txt(self):
        info = mock.MagicMock()
        info.port = 8080
        info.parsed_addresses.return_value = ["10.0.0.1"]
        info.properties = {}
        p = _peer_from_service_info(info, "fallback-host")
        self.assertEqual(p.host, "fallback-host")


class StartWithoutZeroconfTests(unittest.TestCase):
    """When zeroconf isn't installed, start() must return False and the
    rest of the system must continue working."""

    def setUp(self):
        discovery._reset_for_tests()

    def tearDown(self):
        discovery._reset_for_tests()

    def test_start_without_zeroconf_returns_false(self):
        # Simulate "zeroconf not importable" by patching the import.
        with mock.patch.dict(sys.modules, {"zeroconf": None}):
            result = discovery.start(loop=None, app_meta=AppMeta(host="x"))
        self.assertFalse(result)
        self.assertFalse(discovery.is_running())
        # list_peers() still works even when discovery never started.
        self.assertEqual(discovery.list_peers(), [])


class AppMetaTests(unittest.TestCase):

    def test_txt_record_serialises_lists(self):
        m = AppMeta(host="scanpi1", tools=["op25", "gmrs"],
                    role="pi", version="0.4.0",
                    dashboard_url="http://scanpi1.local:8080/")
        txt = m.txt_record()
        self.assertEqual(txt["host"], "scanpi1")
        self.assertEqual(txt["tools"], "op25,gmrs")
        self.assertEqual(txt["role"], "pi")


if __name__ == "__main__":
    unittest.main()
