"""Unit tests for federation.correlator.

These tests run without paho-mqtt, without a running mosquitto, and
without any network I/O. The Correlator class is exercised in two ways:

  * Pure-function paths (canonical_key, add_capture, get_canonical,
    prune_old, recent_canonical) — direct calls, no broker needed.
  * MQTT subscribe path — exercised with a fake paho client that records
    subscribe / message_callback_add / message_callback_remove / publish
    calls and lets the test push messages through ``_on_message``
    directly. This avoids any threading / IO and keeps the test
    deterministic.

Run with:  python -m pytest src/scanpi/federation/tests/test_correlator.py -v
"""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
SRC_ROOT = HERE.parents[3]   # ...\src
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from scanpi.federation import correlator   # noqa: E402
from scanpi.federation.correlator import (   # noqa: E402
    Correlator,
    extract_nac_hex,
    extract_wacn_hex,
    TS_BUCKET_HZ,
    CALL_TOPIC_PATTERN,
    CANONICAL_TOPIC_SUFFIX_PREFIX,
)


def _make_capture(*,
                   source_host="scanpi1",
                   call_id=1,
                   nac="0x3a6",
                   wacn="0xbee00",
                   tgid=12345,
                   source_rid=42,
                   start_ts=1_700_000_000.123,
                   end_ts=None,
                   tg_name=None,
                   transcript=None,
                   audio_url=None,
                   snr_db=None,
                   rssi_db=None,
                   clip_path=None,
                   **extra) -> dict:
    out = {
        "source_host": source_host,
        "call_id": call_id,
        "nac": nac,
        "wacn": wacn,
        "tgid": tgid,
        "source_rid": source_rid,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "tg_name": tg_name,
        "transcript": transcript,
        "audio_url": audio_url,
        "snr_db": snr_db,
        "rssi_db": rssi_db,
        "clip_path": clip_path,
    }
    out.update(extra)
    return out


# ============================================================ helpers


class HexNormaliseTests(unittest.TestCase):
    """The canonical key depends on byte-identical hex strings — be paranoid."""

    def test_strips_0x_prefix(self):
        self.assertEqual(extract_nac_hex({"nac": "0x3A6"}), "3a6")
        self.assertEqual(extract_nac_hex({"nac": "3A6"}), "3a6")

    def test_int_input(self):
        # 0x3a6 == 934
        self.assertEqual(extract_nac_hex({"nac": 934}), "3a6")

    def test_missing_or_empty_returns_zero(self):
        self.assertEqual(extract_nac_hex({}), "0")
        self.assertEqual(extract_nac_hex({"nac": None}), "0")
        self.assertEqual(extract_nac_hex({"nac": ""}), "0")
        self.assertEqual(extract_nac_hex({"nac": "not-hex"}), "0")

    def test_uppercase_keys_supported(self):
        self.assertEqual(extract_nac_hex({"NAC": "0x3A6"}), "3a6")
        self.assertEqual(extract_wacn_hex({"WACN": "0xbee00"}), "bee00")


# ============================================================ canonical_key


class CanonicalKeyTests(unittest.TestCase):
    """canonical_key MUST be deterministic — two correlators handed the
    same call dict must arrive at byte-identical keys, otherwise the
    no-SPOF design breaks."""

    def test_basic_key_format(self):
        c = _make_capture(nac="0x3a6", wacn="0xbee00",
                          tgid=12345, source_rid=42,
                          start_ts=1_700_000_000.0)
        key = Correlator.canonical_key(c)
        # nac:wacn:tgid:rid:tsbucket, tsbucket = int(1_700_000_000.0 * 2)
        self.assertEqual(key, "3a6:bee00:12345:42:3400000000")

    def test_determinism_across_calls(self):
        c1 = _make_capture(call_id=1, source_host="alpha")
        c2 = _make_capture(call_id=99, source_host="bravo")  # different node
        self.assertEqual(Correlator.canonical_key(c1),
                         Correlator.canonical_key(c2))

    def test_500ms_bucketing(self):
        """Two captures with timestamps within 500ms of each other land in
        the same bucket; one outside drifts to the next."""
        base = 1_700_000_000.000
        c0 = _make_capture(start_ts=base)
        c499 = _make_capture(start_ts=base + 0.499)
        c500 = _make_capture(start_ts=base + 0.500)
        c999 = _make_capture(start_ts=base + 0.999)
        self.assertEqual(Correlator.canonical_key(c0),
                         Correlator.canonical_key(c499))
        self.assertEqual(Correlator.canonical_key(c500),
                         Correlator.canonical_key(c999))
        self.assertNotEqual(Correlator.canonical_key(c0),
                            Correlator.canonical_key(c500))

    def test_different_tgid_yields_different_key(self):
        c1 = _make_capture(tgid=100)
        c2 = _make_capture(tgid=200)
        self.assertNotEqual(Correlator.canonical_key(c1),
                            Correlator.canonical_key(c2))

    def test_different_rid_yields_different_key(self):
        c1 = _make_capture(source_rid=11)
        c2 = _make_capture(source_rid=22)
        self.assertNotEqual(Correlator.canonical_key(c1),
                            Correlator.canonical_key(c2))

    def test_different_nac_yields_different_key(self):
        c1 = _make_capture(nac="0x3a6")
        c2 = _make_capture(nac="0x3a7")
        self.assertNotEqual(Correlator.canonical_key(c1),
                            Correlator.canonical_key(c2))

    def test_missing_nac_collapses_to_zero(self):
        c = _make_capture(nac=None, wacn=None)
        key = Correlator.canonical_key(c)
        self.assertTrue(key.startswith("0:0:"))

    def test_alternate_rid_field_names(self):
        # rid / source_rid / src_rid / srcRid all map to the same field
        for field in ("rid", "source_rid", "src_rid", "srcRid"):
            c = _make_capture()
            c.pop("source_rid", None)
            c[field] = 99
            self.assertTrue(Correlator.canonical_key(c).endswith(":99:"
                            + str(int(c["start_ts"] * TS_BUCKET_HZ))))


# ============================================================ add_capture


class AddCaptureTests(unittest.TestCase):

    def setUp(self):
        self.c = Correlator(source_host="self")

    def test_first_capture_creates_bucket(self):
        cap = _make_capture(source_host="scanpi1", call_id=1)
        key = self.c.add_capture(cap)
        rec = self.c.get_canonical(key)
        self.assertIsNotNone(rec)
        self.assertEqual(len(rec["captures"]), 1)
        self.assertEqual(rec["canonical_call"]["capturing_nodes"], 1)

    def test_two_distinct_nodes_merge(self):
        cap_a = _make_capture(source_host="scanpi1", call_id=1)
        cap_b = _make_capture(source_host="scanpi2", call_id=99)
        key_a = self.c.add_capture(cap_a)
        key_b = self.c.add_capture(cap_b)
        self.assertEqual(key_a, key_b)
        rec = self.c.get_canonical(key_a)
        self.assertEqual(len(rec["captures"]), 2)
        self.assertEqual(rec["canonical_call"]["capturing_nodes"], 2)
        self.assertEqual(set(rec["canonical_call"]["capturing_hosts"]),
                         {"scanpi1", "scanpi2"})

    def test_replay_same_source_call_id_dedups(self):
        cap = _make_capture(source_host="scanpi1", call_id=1, transcript=None)
        self.c.add_capture(cap)
        cap2 = dict(cap)
        cap2["transcript"] = "now with transcript"
        key = self.c.add_capture(cap2)
        rec = self.c.get_canonical(key)
        self.assertEqual(len(rec["captures"]), 1)
        # The newer capture replaced the older — transcript should be updated.
        self.assertEqual(rec["captures"][0]["transcript"], "now with transcript")

    def test_get_canonical_returns_none_for_unknown_key(self):
        self.assertIsNone(self.c.get_canonical("0:0:0:0:0"))


# ============================================================ get_canonical


class GetCanonicalMergeTests(unittest.TestCase):

    def setUp(self):
        self.c = Correlator(source_host="self")

    def test_best_audio_url_picks_max_snr(self):
        # Three captures of the same call, varying SNR.
        for host, snr, url in (
            ("scanpi1", 5.0,  "http://scanpi1:8080/tools/op25/api/clip/1"),
            ("scanpi2", 12.0, "http://scanpi2:8080/tools/op25/api/clip/99"),   # winner
            ("scanpi3", 8.0,  "http://scanpi3:8080/tools/op25/api/clip/42"),
        ):
            self.c.add_capture(_make_capture(
                source_host=host, call_id=hash(host) & 0xFFFF,
                snr_db=snr, audio_url=url,
            ))
        key = Correlator.canonical_key(_make_capture())
        rec = self.c.get_canonical(key)
        self.assertEqual(rec["canonical_call"]["best_audio_url"],
                         "http://scanpi2:8080/tools/op25/api/clip/99")

    def test_best_audio_url_falls_back_to_rssi(self):
        # No SNR — falls back to RSSI ordering.
        for host, rssi, url in (
            ("scanpi1", -70.0, "url-a"),
            ("scanpi2", -60.0, "url-b"),  # winner (higher = stronger)
            ("scanpi3", -80.0, "url-c"),
        ):
            self.c.add_capture(_make_capture(
                source_host=host, call_id=hash(host) & 0xFFFF,
                rssi_db=rssi, audio_url=url,
            ))
        key = Correlator.canonical_key(_make_capture())
        rec = self.c.get_canonical(key)
        self.assertEqual(rec["canonical_call"]["best_audio_url"], "url-b")

    def test_best_audio_url_no_metrics_picks_first_non_empty(self):
        for host, url in (
            ("scanpi1", "url-a"),
            ("scanpi2", "url-b"),
            ("scanpi3", "url-c"),
        ):
            self.c.add_capture(_make_capture(
                source_host=host, call_id=hash(host) & 0xFFFF,
                audio_url=url,
            ))
        key = Correlator.canonical_key(_make_capture())
        rec = self.c.get_canonical(key)
        # All identical scores — sorted by host name, "scanpi1" wins.
        self.assertEqual(rec["canonical_call"]["best_audio_url"], "url-a")

    def test_capturing_nodes_count(self):
        for host in ("a", "b", "c"):
            self.c.add_capture(_make_capture(
                source_host=host, call_id=hash(host) & 0xFFFF,
            ))
        key = Correlator.canonical_key(_make_capture())
        rec = self.c.get_canonical(key)
        self.assertEqual(rec["canonical_call"]["capturing_nodes"], 3)

    def test_start_ts_is_earliest(self):
        base = 1_700_000_000.0
        for host, ts in (("a", base + 0.10), ("b", base + 0.05), ("c", base + 0.40)):
            self.c.add_capture(_make_capture(
                source_host=host, call_id=hash(host) & 0xFFFF,
                start_ts=ts,
            ))
        key = Correlator.canonical_key(_make_capture(start_ts=base + 0.10))
        rec = self.c.get_canonical(key)
        self.assertAlmostEqual(rec["canonical_call"]["start_ts"], base + 0.05)

    def test_end_ts_is_latest(self):
        for host, end in (("a", 1700_000_010.0), ("b", 1700_000_012.5), ("c", 1700_000_011.0)):
            self.c.add_capture(_make_capture(
                source_host=host, call_id=hash(host) & 0xFFFF,
                end_ts=end,
            ))
        key = Correlator.canonical_key(_make_capture())
        rec = self.c.get_canonical(key)
        self.assertAlmostEqual(rec["canonical_call"]["end_ts"], 1700_000_012.5)

    def test_first_non_empty_transcript_wins(self):
        # If only one node managed to transcribe, that transcript surfaces.
        self.c.add_capture(_make_capture(
            source_host="scanpi1", call_id=1, transcript=None,
        ))
        self.c.add_capture(_make_capture(
            source_host="scanpi2", call_id=99, transcript="all units stand by",
        ))
        key = Correlator.canonical_key(_make_capture())
        rec = self.c.get_canonical(key)
        self.assertEqual(rec["canonical_call"]["transcript"],
                         "all units stand by")


# ============================================================ prune_old


class PruneOldTests(unittest.TestCase):

    def test_drops_buckets_older_than_max_age(self):
        c = Correlator(source_host="self", max_age_s=600)
        # Add one capture, then rewind its first-seen ts manually.
        cap = _make_capture()
        key = c.add_capture(cap)
        # Pretend the bucket was created 2 hours ago.
        c._bucket_first_ts[key] = time.time() - 7200
        dropped = c.prune_old()
        self.assertEqual(dropped, 1)
        self.assertIsNone(c.get_canonical(key))

    def test_keeps_fresh_buckets(self):
        c = Correlator(source_host="self", max_age_s=600)
        cap = _make_capture()
        key = c.add_capture(cap)
        dropped = c.prune_old()
        self.assertEqual(dropped, 0)
        self.assertIsNotNone(c.get_canonical(key))

    def test_max_age_override_argument(self):
        c = Correlator(source_host="self", max_age_s=600)
        cap = _make_capture()
        key = c.add_capture(cap)
        c._bucket_first_ts[key] = time.time() - 100
        # Default max_age=600 keeps it.
        self.assertEqual(c.prune_old(), 0)
        # Override max_age=10 drops it.
        self.assertEqual(c.prune_old(max_age_s=10), 1)
        self.assertIsNone(c.get_canonical(key))


# ============================================================ recent_canonical


class RecentCanonicalTests(unittest.TestCase):

    def test_filters_by_since_s(self):
        c = Correlator(source_host="self")
        now = time.time()
        cap_recent = _make_capture(call_id=1, start_ts=now - 30)
        cap_old = _make_capture(call_id=2, tgid=99999,  # different TG -> different bucket
                                  start_ts=now - 3600)
        c.add_capture(cap_recent)
        c.add_capture(cap_old)
        recs = c.recent_canonical(since_s=300)
        keys = [r["canonical_key"] for r in recs]
        self.assertEqual(len(recs), 1)
        self.assertIn(Correlator.canonical_key(cap_recent), keys)

    def test_newest_first(self):
        c = Correlator(source_host="self")
        now = time.time()
        # Three buckets at decreasing ages, distinct tgids.
        c.add_capture(_make_capture(call_id=1, tgid=100, start_ts=now - 60))
        c.add_capture(_make_capture(call_id=2, tgid=200, start_ts=now - 30))
        c.add_capture(_make_capture(call_id=3, tgid=300, start_ts=now - 90))
        recs = c.recent_canonical(since_s=300)
        starts = [r["canonical_call"]["start_ts"] for r in recs]
        self.assertEqual(starts, sorted(starts, reverse=True))


# ============================================================ multi-correlator convergence


class MultiCorrelatorConvergenceTests(unittest.TestCase):
    """The architectural payoff: two correlators handed the same set of
    captures arrive at byte-identical canonical records.  This is what
    makes "any peer can run the correlator role" work without a central
    authority."""

    def test_two_correlators_produce_identical_records(self):
        captures = [
            _make_capture(source_host="scanpi1", call_id=10,
                          snr_db=8.0, audio_url="u-scanpi1",
                          transcript=None, tg_name="Disp"),
            _make_capture(source_host="scanpi2", call_id=99,
                          snr_db=14.0, audio_url="u-scanpi2",
                          transcript="copy", tg_name="Disp"),
            _make_capture(source_host="scanpi3", call_id=42,
                          snr_db=11.0, audio_url="u-scanpi3",
                          transcript=None, tg_name="Disp"),
        ]
        c1 = Correlator(source_host="correlator-alpha")
        c2 = Correlator(source_host="correlator-bravo")
        # Feed in different orders to prove order independence.
        for cap in captures:
            c1.add_capture(cap)
        for cap in reversed(captures):
            c2.add_capture(cap)
        key1 = Correlator.canonical_key(captures[0])
        key2 = Correlator.canonical_key(captures[-1])
        self.assertEqual(key1, key2)
        rec1 = c1.get_canonical(key1)
        rec2 = c2.get_canonical(key2)
        # Same canonical_call summary on both.
        self.assertEqual(rec1["canonical_call"], rec2["canonical_call"])
        # In particular, best_audio_url converged.
        self.assertEqual(rec1["canonical_call"]["best_audio_url"], "u-scanpi2")
        self.assertEqual(rec1["canonical_call"]["capturing_nodes"], 3)
        # Capture sets equal regardless of order (compare by (host, id)).
        ids1 = {(c["source_host"], c["call_id"]) for c in rec1["captures"]}
        ids2 = {(c["source_host"], c["call_id"]) for c in rec2["captures"]}
        self.assertEqual(ids1, ids2)


# ============================================================ MQTT subscribe path


class FakeMqttMessage:
    """Minimal stand-in for paho's MQTTMessage."""

    def __init__(self, topic: str, payload):
        self.topic = topic
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        self.payload = payload


class FakeMqttClient:
    """Records subscribe / message_callback_add / publish calls so the
    test can assert behaviour without a real broker."""

    def __init__(self, subscribe_rc=0):
        self._subscribe_rc = subscribe_rc
        self.subscriptions: list[tuple[str, int]] = []
        self.unsubscribed: list[str] = []
        self.callbacks: dict[str, callable] = {}
        self.removed_callbacks: list[str] = []
        self.published: list[tuple[str, str, int, bool]] = []

    def subscribe(self, topic, qos=0):
        self.subscriptions.append((topic, qos))
        return (self._subscribe_rc, 1)

    def unsubscribe(self, topic):
        self.unsubscribed.append(topic)
        return (0, 2)

    def message_callback_add(self, topic, cb):
        self.callbacks[topic] = cb

    def message_callback_remove(self, topic):
        if topic in self.callbacks:
            del self.callbacks[topic]
        self.removed_callbacks.append(topic)

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))
        info = mock.MagicMock()
        info.rc = 0
        return info


class MqttSubscribeTests(unittest.TestCase):

    def test_start_subscribes_and_registers_callback(self):
        c = Correlator(source_host="self")
        client = FakeMqttClient()
        ok = c.start(client)
        self.assertTrue(ok)
        self.assertTrue(c.is_running())
        # Subscribed to scanpi/+/op25/call/#.
        self.assertEqual(client.subscriptions, [(CALL_TOPIC_PATTERN, 0)])
        # Registered a per-topic callback (paho's filtered-delivery).
        self.assertIn(CALL_TOPIC_PATTERN, client.callbacks)

    def test_double_start_is_noop(self):
        c = Correlator(source_host="self")
        client = FakeMqttClient()
        self.assertTrue(c.start(client))
        # Second call returns True but doesn't double-subscribe.
        self.assertTrue(c.start(client))
        self.assertEqual(len(client.subscriptions), 1)

    def test_start_returns_false_on_subscribe_rc_nonzero(self):
        c = Correlator(source_host="self")
        client = FakeMqttClient(subscribe_rc=128)
        ok = c.start(client)
        self.assertFalse(ok)
        self.assertFalse(c.is_running())

    def test_stop_unsubscribes_and_removes_callback(self):
        c = Correlator(source_host="self")
        client = FakeMqttClient()
        c.start(client)
        c.stop()
        self.assertFalse(c.is_running())
        self.assertIn(CALL_TOPIC_PATTERN, client.unsubscribed)
        self.assertIn(CALL_TOPIC_PATTERN, client.removed_callbacks)

    def test_on_message_adds_capture_and_fires_canonical(self):
        c = Correlator(source_host="self")
        client = FakeMqttClient()
        seen = []
        c.start(client, on_canonical=lambda key, rec: seen.append((key, rec)))
        msg = FakeMqttMessage(
            topic="scanpi/scanpi1/op25/call/1",
            payload=_make_capture(source_host="scanpi1", call_id=1),
        )
        c._on_message(client, None, msg)
        # add_capture stored it.
        self.assertEqual(c.stats()["buckets"], 1)
        # Callback fired with the canonical record.
        self.assertEqual(len(seen), 1)
        key, rec = seen[0]
        self.assertEqual(rec["canonical_call"]["capturing_nodes"], 1)

    def test_on_message_backfills_source_host_from_topic(self):
        """Provenance must come from the topic when the payload omits it."""
        c = Correlator(source_host="self")
        client = FakeMqttClient()
        c.start(client)
        # Payload without source_host — the topic should be authoritative.
        cap = _make_capture(call_id=5)
        cap.pop("source_host", None)
        msg = FakeMqttMessage(
            topic="scanpi/scanpi-fromtopic/op25/call/5",
            payload=cap,
        )
        c._on_message(client, None, msg)
        key = Correlator.canonical_key(cap)
        rec = c.get_canonical(key)
        hosts = rec["canonical_call"]["capturing_hosts"]
        self.assertIn("scanpi-fromtopic", hosts)

    def test_on_message_swallows_bad_json(self):
        """A peer sending garbage must not crash the correlator thread."""
        c = Correlator(source_host="self")
        client = FakeMqttClient()
        c.start(client)
        msg = FakeMqttMessage(topic="scanpi/x/op25/call/1",
                              payload=b"not-json{")
        # Should not raise.
        c._on_message(client, None, msg)
        self.assertEqual(c.stats()["buckets"], 0)

    def test_on_message_swallows_non_dict_payload(self):
        c = Correlator(source_host="self")
        client = FakeMqttClient()
        c.start(client)
        msg = FakeMqttMessage(topic="scanpi/x/op25/call/1",
                              payload="[1,2,3]")   # valid JSON, not a dict
        c._on_message(client, None, msg)
        self.assertEqual(c.stats()["buckets"], 0)

    def test_on_message_fires_callback_only_when_capture_count_changes(self):
        """Replaying the same capture (broker redelivery, e.g.) shouldn't
        spam the on_canonical callback."""
        c = Correlator(source_host="self")
        client = FakeMqttClient()
        seen = []
        c.start(client, on_canonical=lambda key, rec: seen.append(key))
        cap = _make_capture(source_host="scanpi1", call_id=1)
        msg = FakeMqttMessage(topic="scanpi/scanpi1/op25/call/1", payload=cap)
        c._on_message(client, None, msg)
        c._on_message(client, None, msg)
        self.assertEqual(len(seen), 1)
        # A capture from a new host DOES fire the callback.
        cap2 = _make_capture(source_host="scanpi2", call_id=99)
        c._on_message(client, None, FakeMqttMessage(
            topic="scanpi/scanpi2/op25/call/99", payload=cap2))
        self.assertEqual(len(seen), 2)


# ============================================================ publish_canonical helper


class PublishCanonicalTests(unittest.TestCase):

    def test_publish_canonical_writes_to_topic(self):
        client = FakeMqttClient()
        rec = {"canonical_call": {"tgid": 1234}, "captures": []}
        ok = correlator.publish_canonical(client, "scanpi-self",
                                          "3a6:bee00:1234:42:1000", rec)
        self.assertTrue(ok)
        # The first published topic must be the source-tagged canonical topic.
        topics = [t for (t, _, _, _) in client.published]
        # mqtt_topics.publish also writes a legacy-shim mirror (un-tagged).
        # The first publish is the source-tagged one.
        self.assertTrue(any(
            t.startswith("scanpi/")
            and CANONICAL_TOPIC_SUFFIX_PREFIX + "3a6:bee00:1234:42:1000" in t
            for t in topics
        ))

    def test_publish_canonical_returns_false_for_none_client(self):
        ok = correlator.publish_canonical(None, "host", "k", {})
        self.assertFalse(ok)


# ============================================================ topic pattern constant


class TopicPatternTests(unittest.TestCase):
    """If we change the subscribed topic, peers stop converging — pin it."""

    def test_call_topic_pattern_is_stable(self):
        self.assertEqual(CALL_TOPIC_PATTERN, "scanpi/+/op25/call/#")

    def test_canonical_suffix_is_stable(self):
        self.assertEqual(CANONICAL_TOPIC_SUFFIX_PREFIX,
                         "op25/canonical_call/")


if __name__ == "__main__":
    unittest.main()
