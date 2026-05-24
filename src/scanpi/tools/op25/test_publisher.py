"""Unit tests for op25.publisher — finalized-call MQTT publisher.

Focuses on the pure-function audio-URL derivation and the configuration
plumbing. The full connect / publish loop relies on paho-mqtt and is not
exercised here; the federation correlator tests cover that path with a
fake client.

Run with:  python -m pytest src/scanpi/tools/op25/test_publisher.py -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
SRC_ROOT = HERE.parents[3]   # ...\src
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from scanpi.tools.op25.publisher import (   # noqa: E402
    CallPublisher,
    CallPublisherConfig,
    DEFAULT_WEB_PORT,
    build_audio_url,
    derive_audio_url_base,
)


class AudioUrlBaseDerivationTests(unittest.TestCase):
    """The federation correlator picks best_audio_url across captures —
    the URL MUST be peer-reachable, never localhost. These tests pin the
    contract."""

    def test_explicit_profile_base_wins(self):
        self.assertEqual(
            derive_audio_url_base("http://scanpi1.local:8080"),
            "http://scanpi1.local:8080",
        )

    def test_explicit_profile_base_strips_trailing_slash(self):
        self.assertEqual(
            derive_audio_url_base("http://scanpi1.local:8080/"),
            "http://scanpi1.local:8080",
        )

    def test_auto_derive_uses_hostname_and_port(self):
        self.assertEqual(
            derive_audio_url_base(hostname="myhost", web_port=8090),
            "http://myhost:8090",
        )

    def test_auto_derive_default_port(self):
        self.assertEqual(
            derive_audio_url_base(hostname="myhost"),
            f"http://myhost:{DEFAULT_WEB_PORT}",
        )

    def test_empty_profile_base_triggers_auto(self):
        # "" should be treated as "not set" → auto-derive.
        out = derive_audio_url_base("", hostname="anchor", web_port=8080)
        self.assertEqual(out, "http://anchor:8080")

    def test_build_audio_url_combines_base_and_clip_path(self):
        self.assertEqual(
            build_audio_url(42, profile_base="http://scanpi1:8080"),
            "http://scanpi1:8080/tools/op25/api/clip/42",
        )


class CallPublisherConfigTests(unittest.TestCase):

    def test_audio_url_for_uses_profile_base(self):
        cfg = CallPublisherConfig(audio_url_base="http://scanpi1:8080")
        p = CallPublisher(cfg)
        self.assertEqual(
            p.audio_url_for(99),
            "http://scanpi1:8080/tools/op25/api/clip/99",
        )

    def test_audio_url_for_falls_back_to_hostname(self):
        cfg = CallPublisherConfig(audio_url_base="", web_port=8080)
        p = CallPublisher(cfg)
        url = p.audio_url_for(1)
        # We can't pin the exact hostname (varies per machine) — assert
        # the shape and that it's NOT localhost.
        self.assertIn("/tools/op25/api/clip/1", url)
        self.assertNotIn("localhost", url)
        self.assertNotIn("127.0.0.1", url)
        self.assertTrue(url.startswith("http://"))


if __name__ == "__main__":
    unittest.main()
