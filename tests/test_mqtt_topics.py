"""Unit tests for scanpi.mqtt_topics — the source-tag MQTT helper."""
from __future__ import annotations

import socket
from unittest.mock import MagicMock

import pytest

from scanpi import mqtt_topics


# ----- topic() ----------------------------------------------------------------


def test_topic_prepends_source_host():
    """``topic(suffix)`` returns ``scanpi/<gethostname>/<suffix>``."""
    assert mqtt_topics.topic("foo") == f"scanpi/{socket.gethostname()}/foo"


def test_topic_matches_module_cached_host():
    """The module caches ``socket.gethostname()`` at import for stable topics
    across the process lifetime — the cached value is what ``topic()`` uses."""
    assert mqtt_topics.SOURCE_HOST == socket.gethostname()
    assert mqtt_topics.topic("foo") == f"scanpi/{mqtt_topics.SOURCE_HOST}/foo"


def test_topic_strips_leading_slash():
    """Leading slashes in the suffix don't create a double-slash topic."""
    assert mqtt_topics.topic("/op25/call") == f"scanpi/{mqtt_topics.SOURCE_HOST}/op25/call"


def test_topic_handles_nested_path():
    """Multi-segment suffixes are passed through verbatim under the prefix."""
    assert (
        mqtt_topics.topic("alerts/critical/op25")
        == f"scanpi/{mqtt_topics.SOURCE_HOST}/alerts/critical/op25"
    )


def test_topic_empty_suffix_is_just_prefix():
    """Empty suffix yields the bare ``scanpi/<host>/`` prefix."""
    assert mqtt_topics.topic("") == f"scanpi/{mqtt_topics.SOURCE_HOST}/"


def test_topic_rejects_non_string():
    """Non-string suffixes raise — catches silent bugs early."""
    with pytest.raises(TypeError):
        mqtt_topics.topic(123)  # type: ignore[arg-type]


# ----- publish() --------------------------------------------------------------


def test_publish_routes_to_tagged_topic():
    """``publish`` calls ``client.publish`` on the source-tagged topic."""
    client = MagicMock()
    mqtt_topics.publish(client, "op25/call", b"payload", qos=1)
    tagged = f"scanpi/{mqtt_topics.SOURCE_HOST}/op25/call"
    # First positional call is the tagged topic; kwargs forwarded.
    first_call = client.publish.call_args_list[0]
    assert first_call.args[0] == tagged
    assert first_call.args[1] == b"payload"
    assert first_call.kwargs == {"qos": 1}


def test_publish_mirrors_legacy_when_shim_enabled(monkeypatch):
    """When LEGACY_TOPICS_ENABLED is True, publish also fires on ``scanpi/<suffix>``."""
    monkeypatch.setattr(mqtt_topics, "LEGACY_TOPICS_ENABLED", True)
    client = MagicMock()
    mqtt_topics.publish(client, "op25/call", b"payload", qos=1)
    topics = [c.args[0] for c in client.publish.call_args_list]
    assert f"scanpi/{mqtt_topics.SOURCE_HOST}/op25/call" in topics
    assert "scanpi/op25/call" in topics
    assert len(topics) == 2


def test_publish_skips_legacy_when_shim_disabled(monkeypatch):
    """With shim off, only the tagged topic gets the message."""
    monkeypatch.setattr(mqtt_topics, "LEGACY_TOPICS_ENABLED", False)
    client = MagicMock()
    mqtt_topics.publish(client, "op25/call", b"payload")
    assert client.publish.call_count == 1
    assert client.publish.call_args.args[0] == f"scanpi/{mqtt_topics.SOURCE_HOST}/op25/call"


def test_publish_returns_tagged_info(monkeypatch):
    """The publish-info object returned should be the tagged-topic call's."""
    monkeypatch.setattr(mqtt_topics, "LEGACY_TOPICS_ENABLED", True)
    client = MagicMock()
    tagged_info = object()
    legacy_info = object()
    client.publish.side_effect = [tagged_info, legacy_info]
    got = mqtt_topics.publish(client, "op25/call", b"x")
    assert got is tagged_info


def test_publish_legacy_mirror_failure_does_not_propagate(monkeypatch):
    """If the legacy mirror call raises, the tagged publish still returns OK."""
    monkeypatch.setattr(mqtt_topics, "LEGACY_TOPICS_ENABLED", True)
    client = MagicMock()
    tagged_info = object()
    client.publish.side_effect = [tagged_info, RuntimeError("broker rejected legacy")]
    # Must not raise — legacy mirror is best-effort only.
    got = mqtt_topics.publish(client, "op25/call", b"x")
    assert got is tagged_info


# ----- Integration: alerts.publisher routes through the helper -----------------


def test_alerts_publisher_emits_tagged_topic(monkeypatch):
    """``alerts.publisher.MQTTPublisher.publish_alert`` should route through the
    centralized helper, producing ``scanpi/<host>/alerts/<sev>/<src>`` (plus the
    legacy mirror while the shim is on)."""
    # Stub fastapi so the alerts package __init__ imports cleanly even without
    # fastapi installed in the test env.
    import sys
    import types
    if "fastapi" not in sys.modules:
        fa = types.ModuleType("fastapi")
        fa.APIRouter = type("APIRouter", (), {})
        fa.HTTPException = type("HTTPException", (Exception,), {})
        fa.Request = type("Request", (), {})
        sys.modules["fastapi"] = fa
        sys.modules["fastapi.responses"] = types.ModuleType("fastapi.responses")
        sys.modules["fastapi.responses"].JSONResponse = object  # type: ignore[attr-defined]

    from scanpi.tools.alerts import publisher as pub_mod

    # Force the shim on for this test so we can assert both topics fire.
    monkeypatch.setattr(mqtt_topics, "LEGACY_TOPICS_ENABLED", True)

    p = pub_mod.MQTTPublisher(pub_mod.MQTTConfig())
    fake_client = MagicMock()
    # paho's publish() returns an MQTTMessageInfo with rc=0 on success.
    # Mirror that so MQTTPublisher.publish_alert reports success.
    fake_client.publish.return_value = types.SimpleNamespace(rc=0)
    p._client = fake_client
    p._connected = True
    # Make pub_mod._MQTT_AVAILABLE truthy so publish_alert proceeds.
    monkeypatch.setattr(pub_mod, "_MQTT_AVAILABLE", True)

    ok = p.publish_alert({"severity": "high", "source": "op25",
                          "transcript": "test"})
    assert ok is True
    topics = [c.args[0] for c in fake_client.publish.call_args_list]
    expected_tagged = f"scanpi/{mqtt_topics.SOURCE_HOST}/alerts/high/op25"
    assert expected_tagged in topics
    assert "scanpi/alerts/high/op25" in topics  # legacy mirror
