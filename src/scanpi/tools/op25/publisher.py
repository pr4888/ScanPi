"""MQTT publisher for finalized OP25 P25 calls.

When a P25 call closes, OP25Tool calls ``publish_call(...)`` here to emit
a JSON payload on ``scanpi/<source_host>/op25/call/<call_id>``. The
federation cross-node correlator (federation/correlator.py) subscribes
to ``scanpi/+/op25/call/#`` and dedupes by the canonical
``(NAC, WACN, TGID, source_rid, ts_bucket_500ms)`` key.

Robustness contract — same as alerts/publisher.py:
  * If paho-mqtt isn't installed or the broker is unreachable, the
    publisher silently no-ops and retries connecting every 30s on a
    background thread. The OP25 tool keeps recording, transcribing and
    serving its UI.
  * Publish call returns False on any failure but never raises.

Audio-URL construction
----------------------
The federation correlator picks ``best_audio_url`` across captures, and
the URL must be peer-reachable — i.e. it CANNOT be ``http://localhost/...``
or a relative path. We build it from:

  * The ``[federation] audio_url_base`` profile knob, if set
    (e.g. ``"http://scanpi1.local:8080"``). Empty by default.
  * Otherwise the auto-derived form
    ``http://<socket.gethostname()>:<web_port>``.

This means a default install on a host called ``scanpi2`` publishes URLs
like ``http://scanpi2:8080/tools/op25/api/clip/123``. That resolves on
the LAN if the operator has DNS/mDNS in place; if not, override
``audio_url_base`` to a Tailscale MagicDNS name or LAN IP.

There is no port detection at runtime — the web port is hard-coded to
8080 to match ``app_v3.py``'s default. If the user changes it, they
should set ``audio_url_base`` explicitly. (See README footnote in
docs/federation.md about why we don't introspect uvicorn's bound port.)
"""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlparse

from ...mqtt_topics import publish as mqtt_publish

log = logging.getLogger(__name__)

try:
    import paho.mqtt.client as mqtt  # type: ignore
    _MQTT_AVAILABLE = True
except ImportError:  # pragma: no cover
    mqtt = None  # type: ignore
    _MQTT_AVAILABLE = False


DEFAULT_URL = "mqtt://localhost:1883"
RETRY_INTERVAL_S = 30.0
DEFAULT_WEB_PORT = 8080
TOPIC_SUFFIX_ROOT = "op25/call"


def derive_audio_url_base(profile_base: str | None = None,
                           hostname: str | None = None,
                           web_port: int = DEFAULT_WEB_PORT) -> str:
    """Return the ``http://<host>:<port>`` prefix used to build
    peer-reachable audio URLs. Trailing slash stripped.

    Pure function — easy to test. Used by :func:`build_audio_url`.
    """
    if profile_base:
        return str(profile_base).rstrip("/")
    h = hostname or socket.gethostname()
    return f"http://{h}:{int(web_port)}"


def build_audio_url(call_id: int, *, profile_base: str | None = None,
                    hostname: str | None = None,
                    web_port: int = DEFAULT_WEB_PORT) -> str:
    """Return a peer-reachable URL for OP25's ``/tools/op25/api/clip/<id>``
    endpoint on the originating host."""
    base = derive_audio_url_base(profile_base, hostname, web_port)
    return f"{base}/tools/op25/api/clip/{int(call_id)}"


@dataclass
class CallPublisherConfig:
    url: str = DEFAULT_URL
    client_id: str = "scanpi-op25"
    keepalive: int = 60
    audio_url_base: str = ""        # [federation] audio_url_base profile knob
    web_port: int = DEFAULT_WEB_PORT

    @classmethod
    def from_env(cls, audio_url_base: str = "",
                 web_port: int = DEFAULT_WEB_PORT) -> "CallPublisherConfig":
        return cls(
            url=os.environ.get("SCANPI_MQTT_URL", DEFAULT_URL),
            audio_url_base=audio_url_base or "",
            web_port=int(web_port),
        )

    def parse(self) -> tuple[str, int, str | None, str | None]:
        u = urlparse(self.url)
        host = u.hostname or "localhost"
        port = u.port or 1883
        return host, port, u.username, u.password


class CallPublisher:
    """Best-effort MQTT publisher for finalized P25 call events.

    Independent paho client (not shared with the alerts publisher — keeps
    failure modes isolated and avoids a circular dep between modules).

    Public API:
        start() / stop()
        publish_call(payload)   -> bool
        is_connected            -> bool
        last_error              -> str | None
        audio_url_for(call_id)  -> str
    """

    def __init__(self, cfg: CallPublisherConfig | None = None):
        self.cfg = cfg or CallPublisherConfig.from_env()
        self._client = None
        self._connected = False
        self._stop = threading.Event()
        self._connect_thread: threading.Thread | None = None
        self._last_error: str | None = None
        self._lock = threading.Lock()

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def available(self) -> bool:
        return _MQTT_AVAILABLE

    def audio_url_for(self, call_id: int) -> str:
        return build_audio_url(call_id,
                               profile_base=self.cfg.audio_url_base,
                               web_port=self.cfg.web_port)

    # --- lifecycle ----------------------------------------------------

    def start(self) -> None:
        if not _MQTT_AVAILABLE:
            log.warning(
                "paho-mqtt not installed — OP25 call publisher disabled "
                "(federation cross-node correlation will not see this node's calls)"
            )
            self._last_error = "paho-mqtt not installed"
            return
        self._stop.clear()
        self._connect_thread = threading.Thread(
            target=self._connect_loop, daemon=True, name="op25-call-mqtt",
        )
        self._connect_thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:   # noqa: BLE001
                log.debug("op25 call publisher disconnect raised", exc_info=True)
        self._connected = False

    # --- connect loop -------------------------------------------------

    def _connect_loop(self) -> None:
        host, port, user, pw = self.cfg.parse()
        # paho-mqtt v2 callback API pinned to v1 (matches alerts/publisher.py
        # post-288abf4).
        try:
            _api_v1 = mqtt.CallbackAPIVersion.VERSION1
            _client_kwargs = dict(
                callback_api_version=_api_v1,
                client_id=f"{self.cfg.client_id}-{uuid.uuid4().hex[:6]}",
                clean_session=True,
            )
        except AttributeError:
            _client_kwargs = dict(
                client_id=f"{self.cfg.client_id}-{uuid.uuid4().hex[:6]}",
                clean_session=True,
            )
        while not self._stop.is_set():
            try:
                client = mqtt.Client(**_client_kwargs)
                if user:
                    client.username_pw_set(user, pw or "")
                client.on_connect = self._on_connect
                client.on_disconnect = self._on_disconnect
                client.connect(host, port, keepalive=self.cfg.keepalive)
                client.loop_start()
                with self._lock:
                    self._client = client
                for _ in range(20):
                    if self._connected or self._stop.is_set():
                        break
                    time.sleep(0.1)
                while not self._stop.is_set() and self._connected:
                    time.sleep(1.0)
                if self._stop.is_set():
                    return
                try:
                    client.loop_stop()
                    client.disconnect()
                except Exception:   # noqa: BLE001
                    pass
            except Exception as e:   # noqa: BLE001
                self._last_error = f"{type(e).__name__}: {e}"
                self._connected = False
                with self._lock:
                    self._client = None
                log.warning(
                    "op25 mqtt connect to %s:%d failed: %s — retrying in %ds",
                    host, port, e, int(RETRY_INTERVAL_S),
                )
            for _ in range(int(RETRY_INTERVAL_S)):
                if self._stop.is_set():
                    return
                time.sleep(1.0)

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self._connected = True
            self._last_error = None
            log.info("op25 call publisher mqtt connected to %s", self.cfg.url)
        else:
            self._connected = False
            self._last_error = f"connect rc={rc}"
            log.warning("op25 call publisher mqtt connect failed rc=%s", rc)

    def _on_disconnect(self, client, userdata, rc):
        self._connected = False
        if rc != 0:
            self._last_error = f"disconnect rc={rc}"
            log.warning("op25 call publisher mqtt disconnected rc=%s", rc)

    # --- publish ------------------------------------------------------

    def publish_call(self, call_id: int, payload: dict) -> bool:
        """Publish a finalized P25 call on
        ``scanpi/<host>/op25/call/<call_id>``.

        Adds the audio URL (peer-reachable, see module docstring) into the
        payload if the caller hasn't already done so. Returns True if the
        publish was queued. Best-effort — caller continues on False.
        """
        if not _MQTT_AVAILABLE:
            return False
        with self._lock:
            client = self._client
        if client is None or not self._connected:
            log.debug(
                "op25 call publisher not connected; skipping publish for call %d "
                "(federation correlator will not see this call from this node)",
                call_id,
            )
            return False
        # Backfill audio_url if missing and there's actually a clip.
        if not payload.get("audio_url") and payload.get("clip_path"):
            payload = dict(payload)
            payload["audio_url"] = self.audio_url_for(call_id)
        suffix = f"{TOPIC_SUFFIX_ROOT}/{int(call_id)}"
        try:
            body = json.dumps(payload, ensure_ascii=False, default=str)
            res = mqtt_publish(client, suffix, body, qos=0, retain=False)
            ok = getattr(res, "rc", 0) == 0
            if not ok:
                self._last_error = f"publish rc={getattr(res, 'rc', '?')}"
            return ok
        except Exception as e:   # noqa: BLE001
            self._last_error = f"publish error: {e}"
            log.exception("op25 call publisher publish failed for call %d", call_id)
            return False
