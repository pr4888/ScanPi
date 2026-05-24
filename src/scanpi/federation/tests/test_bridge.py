"""Unit tests for federation.bridge.

The bridge module shells out to `systemctl reload mosquitto` and writes
under /etc/mosquitto/conf.d/ — neither is appropriate for a unit test.
We exercise it with:

  * SCANPI_BRIDGE_CONFD pointing at a tempdir, so writes/deletes are
    safe.
  * SCANPI_BRIDGE_RELOAD_CMD pointing at a small captured shim so we can
    assert the reload was invoked exactly once per change.

Run with:  python -m pytest src/scanpi/federation/tests/test_bridge.py -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
SRC_ROOT = HERE.parents[3]   # ...\src
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from scanpi.federation import bridge   # noqa: E402


class FakePeer:
    """Duck-typed stand-in for discovery.PeerInfo so the test doesn't have
    to import the full dataclass machinery."""

    def __init__(self, host, ip, port=8080):
        self.host = host
        self.ip = ip
        self.port = port


class BridgeSyncTests(unittest.TestCase):
    """Add/remove cycle for peer confs."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="scanpi-bridge-test-")
        self._prev_confd = os.environ.get("SCANPI_BRIDGE_CONFD")
        self._prev_reload = os.environ.get("SCANPI_BRIDGE_RELOAD_CMD")
        os.environ["SCANPI_BRIDGE_CONFD"] = self.tmp
        # Use `true` (always-zero-exit no-op) as the reload command — we'll
        # patch subprocess.run as well to count calls.
        os.environ["SCANPI_BRIDGE_RELOAD_CMD"] = "scanpi-test-noop"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        if self._prev_confd is None:
            os.environ.pop("SCANPI_BRIDGE_CONFD", None)
        else:
            os.environ["SCANPI_BRIDGE_CONFD"] = self._prev_confd
        if self._prev_reload is None:
            os.environ.pop("SCANPI_BRIDGE_RELOAD_CMD", None)
        else:
            os.environ["SCANPI_BRIDGE_RELOAD_CMD"] = self._prev_reload

    def test_enabled_when_dir_writable(self):
        self.assertTrue(bridge.enabled())

    def test_disabled_when_dir_missing(self):
        os.environ["SCANPI_BRIDGE_CONFD"] = self.tmp + "-does-not-exist"
        self.assertFalse(bridge.enabled())

    def test_sync_adds_new_peer(self):
        peers = [FakePeer("scanpi2", "100.91.90.37")]
        # Patch the resolver so `shutil.which("scanpi-test-noop")` returns
        # a path, and stub subprocess.run so the reload "succeeds".
        with mock.patch.object(bridge.shutil, "which", return_value="/bin/true"), \
             mock.patch.object(bridge.subprocess, "run") as mock_run:
            mock_run.return_value = mock.MagicMock(returncode=0, stderr=b"")
            summary = bridge.sync(peers)
        self.assertEqual(summary["added"], ["scanpi2"])
        self.assertEqual(summary["removed"], [])
        self.assertTrue(summary["reloaded"])
        mock_run.assert_called_once()

        # Conf file exists and contains the expected stanza.
        conf = Path(self.tmp) / "peer-scanpi2.conf"
        self.assertTrue(conf.exists())
        body = conf.read_text()
        self.assertIn("managed-by: scanpi.federation.bridge", body)
        self.assertIn("connection peer-scanpi2", body)
        self.assertIn("address 100.91.90.37:1883", body)
        self.assertIn("topic scanpi/scanpi2/# in 0", body)
        self.assertIn("try_private false", body)
        self.assertIn("cleansession true", body)
        self.assertIn("start_type automatic", body)

    def test_sync_is_idempotent(self):
        peers = [FakePeer("scanpi2", "100.91.90.37")]
        with mock.patch.object(bridge.shutil, "which", return_value="/bin/true"), \
             mock.patch.object(bridge.subprocess, "run") as mock_run:
            mock_run.return_value = mock.MagicMock(returncode=0, stderr=b"")
            bridge.sync(peers)
            mock_run.reset_mock()
            summary = bridge.sync(peers)
            self.assertEqual(summary["added"], [])
            self.assertEqual(summary["removed"], [])
            self.assertFalse(summary["reloaded"])
            mock_run.assert_not_called()

    def test_sync_removes_disappeared_peer(self):
        with mock.patch.object(bridge.shutil, "which", return_value="/bin/true"), \
             mock.patch.object(bridge.subprocess, "run") as mock_run:
            mock_run.return_value = mock.MagicMock(returncode=0, stderr=b"")
            bridge.sync([FakePeer("scanpi2", "100.91.90.37"),
                         FakePeer("scanpi3", "100.99.99.99")])
            mock_run.reset_mock()
            # scanpi3 has disappeared.
            summary = bridge.sync([FakePeer("scanpi2", "100.91.90.37")])
            self.assertEqual(summary["added"], [])
            self.assertEqual(summary["removed"], ["scanpi3"])
            self.assertTrue(summary["reloaded"])
            mock_run.assert_called_once()

        # scanpi3 conf is gone, scanpi2 conf is still present.
        self.assertFalse((Path(self.tmp) / "peer-scanpi3.conf").exists())
        self.assertTrue((Path(self.tmp) / "peer-scanpi2.conf").exists())

    def test_refuses_to_delete_unmanaged_file(self):
        """sync() must not delete a peer-foo.conf file that doesn't carry
        the managed marker — the operator may have written it by hand."""
        hand_written = Path(self.tmp) / "peer-handcrafted.conf"
        hand_written.write_text("# hand-written, not managed by scanpi\n"
                                "connection foo\n")
        with mock.patch.object(bridge.shutil, "which", return_value="/bin/true"), \
             mock.patch.object(bridge.subprocess, "run") as mock_run:
            mock_run.return_value = mock.MagicMock(returncode=0, stderr=b"")
            summary = bridge.sync([])   # no peers; would normally remove all
            self.assertEqual(summary["removed"], [])
            mock_run.assert_not_called()
        self.assertTrue(hand_written.exists())

    def test_sync_disabled_when_confd_unwritable(self):
        os.environ["SCANPI_BRIDGE_CONFD"] = self.tmp + "-bogus"
        summary = bridge.sync([FakePeer("scanpi2", "100.91.90.37")])
        self.assertEqual(summary["added"], [])
        self.assertEqual(summary["removed"], [])
        self.assertFalse(summary["reloaded"])

    def test_skip_peer_with_missing_ip(self):
        with mock.patch.object(bridge.shutil, "which", return_value="/bin/true"), \
             mock.patch.object(bridge.subprocess, "run") as mock_run:
            mock_run.return_value = mock.MagicMock(returncode=0, stderr=b"")
            summary = bridge.sync([FakePeer("scanpi2", "")])   # no IP
            self.assertEqual(summary["added"], [])
            mock_run.assert_not_called()


class ListenerBindingTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="scanpi-bridge-test-")
        self._prev_confd = os.environ.get("SCANPI_BRIDGE_CONFD")
        self._prev_optin = os.environ.get("SCANPI_AUTO_REBIND_MOSQUITTO")
        os.environ["SCANPI_BRIDGE_CONFD"] = self.tmp
        os.environ.pop("SCANPI_AUTO_REBIND_MOSQUITTO", None)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        if self._prev_confd is None:
            os.environ.pop("SCANPI_BRIDGE_CONFD", None)
        else:
            os.environ["SCANPI_BRIDGE_CONFD"] = self._prev_confd
        if self._prev_optin is None:
            os.environ.pop("SCANPI_AUTO_REBIND_MOSQUITTO", None)
        else:
            os.environ["SCANPI_AUTO_REBIND_MOSQUITTO"] = self._prev_optin

    def test_warns_but_does_not_rewrite_by_default(self):
        scanpi_conf = Path(self.tmp) / "scanpi.conf"
        scanpi_conf.write_text("listener 1883 localhost\n"
                               "allow_anonymous true\n")
        out = bridge.check_listener_binding(scanpi_conf)
        self.assertEqual(out["status"], "warning")
        self.assertFalse(out["rewrote"])
        # File untouched.
        self.assertIn("listener 1883 localhost", scanpi_conf.read_text())

    def test_rewrites_when_opted_in(self):
        scanpi_conf = Path(self.tmp) / "scanpi.conf"
        scanpi_conf.write_text("listener 1883 localhost\n"
                               "allow_anonymous true\n")
        os.environ["SCANPI_AUTO_REBIND_MOSQUITTO"] = "1"
        # Stub reload so we don't touch real systemd.
        with mock.patch.object(bridge, "_reload_mosquitto", return_value=True):
            out = bridge.check_listener_binding(scanpi_conf)
        self.assertEqual(out["status"], "rewrote")
        self.assertTrue(out["rewrote"])
        rewritten = scanpi_conf.read_text()
        self.assertIn("listener 1883", rewritten)
        self.assertNotIn("listener 1883 localhost", rewritten)
        # Backup created.
        self.assertTrue(scanpi_conf.with_suffix(".conf.scanpi-bak").exists())

    def test_no_op_when_already_bound_all_interfaces(self):
        scanpi_conf = Path(self.tmp) / "scanpi.conf"
        scanpi_conf.write_text("listener 1883\n"
                               "allow_anonymous true\n")
        out = bridge.check_listener_binding(scanpi_conf)
        self.assertEqual(out["status"], "ok")

    def test_no_config_file(self):
        out = bridge.check_listener_binding(Path(self.tmp) / "nope.conf")
        self.assertEqual(out["status"], "no_config")


class RenderConfTests(unittest.TestCase):

    def test_filename_sanitised(self):
        # A maliciously-named peer must not escape conf.d.
        os.environ["SCANPI_BRIDGE_CONFD"] = "/tmp/scanpi-test"
        try:
            p = bridge._peer_conf_path("../etc/passwd")
            self.assertEqual(p.name, "peer-.._etc_passwd.conf")
            self.assertEqual(p.parent, Path("/tmp/scanpi-test"))
        finally:
            os.environ.pop("SCANPI_BRIDGE_CONFD", None)

    def test_render_includes_required_keys(self):
        body = bridge._render_peer_conf("alice", "10.0.0.5", 1883)
        for line in ("connection peer-alice",
                     "address 10.0.0.5:1883",
                     "topic scanpi/alice/# in 0",
                     "try_private false",
                     "cleansession true",
                     "notifications false",
                     "start_type automatic"):
            self.assertIn(line, body)


if __name__ == "__main__":
    unittest.main()
