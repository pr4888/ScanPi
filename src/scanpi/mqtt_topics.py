"""Centralized MQTT topic helper for ScanPi.

Every MQTT topic this pi publishes is prefixed with ``scanpi/<source_host>/``
so federated subscribers can tell which pi an event came from (see
``docs/federation.md`` for the broader design). The host segment is the
local hostname (``socket.gethostname()``), evaluated once at module import
and cached for the lifetime of the process.

Public API
----------

* :func:`topic` — prepend ``scanpi/<host>/`` to any suffix and return the
  full topic string. Use this everywhere instead of hand-building topic
  paths so the source-tag prefix stays consistent.
* :func:`publish` — thin wrapper around ``client.publish(...)`` that
  routes to the source-tagged topic AND, while the legacy-shim env var is
  set, mirrors the message to the un-tagged topic for backwards compat.
* :data:`SOURCE_HOST` — the cached hostname string, exported for callers
  that need it directly (e.g. mDNS advertisements).
* :data:`LEGACY_TOPICS_ENABLED` — bool snapshot of the legacy-shim env
  var at import time.

Federation contract
-------------------

* Publishers: always go through :func:`publish` (or build topics via
  :func:`topic`) so events carry provenance.
* Subscribers: subscribe to ``scanpi/+/<suffix>`` (wildcard the host
  segment) instead of ``scanpi/<suffix>``. The ``+`` matches exactly one
  level, so per-host topics still demux cleanly per peer.

Backwards-compat shim
---------------------

``SCANPI_MQTT_LEGACY_TOPICS`` controls whether :func:`publish` also
mirrors each message to the un-tagged ``scanpi/<suffix>`` topic. It
defaults to ON (``"1"``) so external subscribers wired up against the
old topic layout keep working through one release cycle.

**To remove the shim** once all known subscribers are on the new
wildcard topic:

1. Audit MQTT broker logs / known subscribers and confirm none still
   bind to bare ``scanpi/<suffix>`` topics.
2. Default ``SCANPI_MQTT_LEGACY_TOPICS`` to ``"0"`` (just flip the
   constant below — env var still overrides).
3. After one more release cycle with the shim opt-in, delete the
   ``_legacy_topic`` branch of :func:`publish` plus this docstring
   section and the ``LEGACY_TOPICS_ENABLED`` export.
"""

from __future__ import annotations

import logging
import os
import socket
from typing import Any

log = logging.getLogger(__name__)

# Resolve hostname exactly once at import time. Re-evaluating per-call
# would create silent topic drift if /etc/hostname changes mid-process
# (e.g. during the scanpi -> scanpi1 rename — see docs/runbook-renames.md).
SOURCE_HOST: str = socket.gethostname()

_TOPIC_PREFIX: str = f"scanpi/{SOURCE_HOST}/"
_LEGACY_PREFIX: str = "scanpi/"

# Backwards-compat shim. Default ON until external subscribers migrate.
LEGACY_TOPICS_ENABLED: bool = os.environ.get(
    "SCANPI_MQTT_LEGACY_TOPICS", "1"
).strip().lower() in ("1", "true", "yes", "on")


def topic(suffix: str) -> str:
    """Return ``scanpi/<source_host>/<suffix>``.

    ``suffix`` may have a leading slash; it's stripped so the result is
    always a single well-formed topic path.
    """
    if not isinstance(suffix, str):
        raise TypeError(f"topic suffix must be str, got {type(suffix).__name__}")
    s = suffix.lstrip("/")
    return _TOPIC_PREFIX + s


def _legacy_topic(suffix: str) -> str:
    """Return the un-tagged ``scanpi/<suffix>`` topic (back-compat shim)."""
    return _LEGACY_PREFIX + suffix.lstrip("/")


def publish(client: Any, suffix: str, payload: Any, **kwargs: Any) -> Any:
    """Publish ``payload`` on the source-tagged topic for ``suffix``.

    Thin wrapper around ``paho.mqtt.client.Client.publish``. Returns the
    publish info object from the tagged-topic call (the legacy-shim
    mirror call's result is logged on failure but otherwise discarded).

    When :data:`LEGACY_TOPICS_ENABLED` is true, the message is also
    mirrored to ``scanpi/<suffix>`` (without the host segment) so
    external subscribers wired up before the source-tag refactor still
    receive events. See the module docstring for shim-removal steps.
    """
    tagged = topic(suffix)
    info = client.publish(tagged, payload, **kwargs)
    if LEGACY_TOPICS_ENABLED:
        legacy = _legacy_topic(suffix)
        # Avoid double-publish if the caller already aimed at the legacy
        # topic (e.g. tests passing a pre-built path through the helper).
        if legacy != tagged:
            try:
                client.publish(legacy, payload, **kwargs)
            except Exception:
                log.debug("legacy-topic mirror publish to %s failed",
                          legacy, exc_info=True)
    return info
