"""Cross-node P25 call correlator.

Implements the design from ``docs/architecture-vision.md`` section 2:

  * Every ScanPi publishes its finalized P25 calls to
    ``scanpi/<source_host>/op25/call/<call_id>``.
  * A correlator role (any peer can run it) subscribes to
    ``scanpi/+/op25/call/#``, dedupes incoming captures by a deterministic
    *canonical key* — ``(NAC, WACN, TGID, source_rid, ts_bucket_500ms)`` —
    and republishes the merged record on
    ``scanpi/<correlator_host>/op25/canonical_call/<call_key>`` listing
    every contributing capture.
  * Because the canonical key is deterministic, two correlators handed the
    same set of captures arrive at byte-identical canonical records. There
    is no central authority and no SPOF (docs/federation.md).

Storage is in-memory only — the correlator is best-effort, lossy by
design, and re-derives state from incoming live MQTT messages. Each
canonical bucket holds a list of capture dicts; ``prune_old()`` evicts
buckets older than 10 minutes by default so memory stays bounded.

Robustness contract (cf. discovery.py / bridge.py):
  * Any failure to connect to mosquitto is logged and swallowed. ``start()``
    returns False, the correlator is disabled, and the rest of scanpi-v3
    keeps running.
  * Callbacks from paho's network thread never raise — exceptions are
    logged and correlation soldiers on.

Public API:
  * class :class:`Correlator`
      - :meth:`canonical_key`     — pure-function call->key derivation
      - :meth:`add_capture`       — adds a capture, returns canonical key
      - :meth:`get_canonical`     — merged ``{canonical_call, captures}`` view
      - :meth:`prune_old`         — drop buckets older than ``max_age_s``
      - :meth:`recent_canonical`  — list of recent canonical records for the API
      - :meth:`start` / :meth:`stop` — paho-mqtt subscriber lifecycle
      - :meth:`is_running`        — bool
  * :func:`extract_nac_hex` / :func:`extract_wacn_hex` — normalise the
    hex-string forms (``"0x3a6"``, ``"3a6"``, integer) into a stable
    lower-case canonical hex string used in the key.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable

log = logging.getLogger(__name__)


# Canonical 500ms bucketing — call start times within the same 500ms
# half-second land in the same bucket. Two captures of the same call
# almost always land within this window even with sub-second clock skew
# across nodes (the dispatch-to-PTT lag dominates).
TS_BUCKET_HZ = 2.0          # buckets-per-second; 2 Hz = 500ms windows
DEFAULT_MAX_AGE_S = 600.0   # drop buckets older than 10 minutes
CALL_TOPIC_PATTERN = "scanpi/+/op25/call/#"
CANONICAL_TOPIC_SUFFIX_PREFIX = "op25/canonical_call/"


# ---------------------------------------------------------------- helpers


def _to_hex(val: Any, default: str = "0") -> str:
    """Normalise NAC / WACN / SYSID into a stable lower-case hex string
    (no ``0x`` prefix). Accepts ``"0x3a6"``, ``"3A6"``, ``934`` (int),
    ``None``, or anything else. The whole canonical-key contract depends
    on byte-identical strings, so be paranoid about formatting.
    """
    if val is None:
        return default
    try:
        if isinstance(val, bool):
            # bool is an int subclass — handle explicitly so True->"1".
            return format(int(val), "x")
        if isinstance(val, int):
            return format(val, "x")
        if isinstance(val, float):
            return format(int(val), "x")
        s = str(val).strip().lower()
        if not s:
            return default
        if s.startswith("0x"):
            s = s[2:]
        # Validate: must be hex digits only. Anything else returns default.
        int(s, 16)
        return s
    except (ValueError, TypeError):
        return default


def extract_nac_hex(call: dict) -> str:
    """Pull NAC out of a call dict and normalise to a stable hex string.
    Looks for ``nac``, then ``NAC`` (case-insensitive)."""
    for k in ("nac", "NAC", "Nac"):
        if k in call:
            return _to_hex(call.get(k))
    return "0"


def extract_wacn_hex(call: dict) -> str:
    """Pull WACN out of a call dict and normalise to a stable hex string."""
    for k in ("wacn", "WACN", "Wacn"):
        if k in call:
            return _to_hex(call.get(k))
    return "0"


def _tg_int(call: dict) -> int:
    """TGID is always an integer in P25 trunked land. Tolerate strings."""
    val = call.get("tgid")
    if val is None:
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _rid_int(call: dict) -> int:
    """Source RID — the radio that keyed up. 0 means "unknown" in OP25's
    log format. We keep 0 as a valid bucket distinguisher because the
    alternative (treating 0 as a wildcard) would collapse all anonymous
    calls into one bucket."""
    for k in ("source_rid", "rid", "src_rid", "srcRid"):
        if k in call:
            val = call.get(k)
            if val is None:
                continue
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
    return 0


def _ts_bucket(call: dict) -> int:
    """Map ``start_ts`` to the 500ms window it falls into.

    The bucket is ``int(start_ts * TS_BUCKET_HZ)`` — independent of which
    clock the capturing node uses, as long as nodes are within ~250ms of
    each other (NTP keeps them inside ~50ms in practice).
    """
    ts = call.get("start_ts") or 0
    try:
        return int(float(ts) * TS_BUCKET_HZ)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- core


class Correlator:
    """Cross-node P25 call deduper + republisher.

    Holds an in-memory ``key -> [captures]`` map. Methods are
    thread-safe — paho's network thread will call ``add_capture`` from
    its own thread while the FastAPI request handlers call
    ``get_canonical`` / ``recent_canonical`` from the event loop.

    Typical lifecycle::

        c = Correlator(source_host=socket.gethostname())
        c.start(mqtt_client, on_canonical=lambda key, rec: ...)
        ...
        c.stop()
    """

    def __init__(self, source_host: str = "",
                 max_age_s: float = DEFAULT_MAX_AGE_S):
        self._source_host = source_host
        self._max_age_s = float(max_age_s)
        # OrderedDict so prune_old can walk insertion order cheaply.
        # key -> list[capture dict]
        self._buckets: "OrderedDict[str, list[dict]]" = OrderedDict()
        # Track when we first saw each bucket — used by prune_old() so we
        # evict by "first capture ts", not "most recent capture ts" (we
        # want late-arriving captures to refresh nothing).
        self._bucket_first_ts: dict[str, float] = {}
        self._lock = threading.Lock()
        # MQTT state
        self._client = None
        self._owns_client = False
        self._on_canonical: Callable[[str, dict], None] | None = None
        self._subscribed = False
        self._running = False

    # ---- pure derivation -------------------------------------------------

    @staticmethod
    def canonical_key(call: dict) -> str:
        """Return ``"<nac>:<wacn>:<tgid>:<rid>:<tsbucket>"`` (all lowercase
        hex/decimal). Pure function: same call dict -> same key, no side
        effects. Two correlators using the same captures derive identical
        keys, which is what makes the design SPOF-free.
        """
        nac = extract_nac_hex(call)
        wacn = extract_wacn_hex(call)
        tg = _tg_int(call)
        rid = _rid_int(call)
        bucket = _ts_bucket(call)
        return f"{nac}:{wacn}:{tg}:{rid}:{bucket}"

    # ---- mutation -------------------------------------------------------

    def add_capture(self, call: dict) -> str:
        """Add a capture to the correct canonical bucket.

        Idempotent on ``(source_host, call_id)`` — replaying the same
        capture (e.g. mosquitto bridge resubscribe) doesn't double-count.
        Returns the canonical key.
        """
        key = self.canonical_key(call)
        host = call.get("source_host") or ""
        cid = call.get("call_id")
        now = time.time()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = []
                self._buckets[key] = bucket
                self._bucket_first_ts[key] = now
            else:
                # Move-to-end so OrderedDict's order stays "most-recently
                # touched bucket last" — handy for the recent_canonical view.
                self._buckets.move_to_end(key)
            # Dedup by (source_host, call_id).
            existing = next(
                (i for i, c in enumerate(bucket)
                 if c.get("source_host") == host
                 and c.get("call_id") == cid
                 and host and cid is not None),
                None,
            )
            if existing is not None:
                bucket[existing] = call
            else:
                bucket.append(call)
        return key

    def prune_old(self, max_age_s: float | None = None) -> int:
        """Drop buckets whose first-seen timestamp is older than
        ``max_age_s`` (defaults to ``self._max_age_s``). Returns the
        number of buckets dropped. Safe to call concurrently with
        add_capture."""
        cutoff = time.time() - (max_age_s if max_age_s is not None else self._max_age_s)
        dropped = 0
        with self._lock:
            for key in list(self._buckets.keys()):
                first = self._bucket_first_ts.get(key, 0.0)
                if first < cutoff:
                    self._buckets.pop(key, None)
                    self._bucket_first_ts.pop(key, None)
                    dropped += 1
        return dropped

    def clear(self) -> None:
        """Wipe all state. Intended for tests."""
        with self._lock:
            self._buckets.clear()
            self._bucket_first_ts.clear()

    # ---- view ----------------------------------------------------------

    def get_canonical(self, key: str) -> dict | None:
        """Return the merged record for ``key`` or ``None`` if no
        captures exist for it.

        The record shape is::

            {
              "canonical_key": str,
              "canonical_call": {
                "nac": str,            # hex string, lowercase, no 0x
                "wacn": str,
                "tgid": int,
                "source_rid": int,
                "ts_bucket": int,      # int(start_ts * 2)
                "start_ts": float,     # earliest start_ts across captures
                "end_ts": float | None, # latest end_ts across captures
                "tg_name": str | None,
                "transcript": str | None,   # first non-empty wins
                "best_audio_url": str | None,
                "capturing_nodes": int,
                "capturing_hosts": [str, ...],
              },
              "captures": [<full capture dicts in arrival order>],
            }
        """
        with self._lock:
            bucket = self._buckets.get(key)
            if not bucket:
                return None
            captures = list(bucket)   # snapshot

        # ---- merge --------------------------------------------------------
        # Parse the deterministic fields back out of the key so the record
        # is self-describing without trusting the first capture's payload.
        try:
            nac, wacn, tg_s, rid_s, bucket_s = key.split(":", 4)
            tgid = int(tg_s)
            source_rid = int(rid_s)
            ts_bucket = int(bucket_s)
        except (ValueError, AttributeError):
            nac, wacn, tgid, source_rid, ts_bucket = "0", "0", 0, 0, 0

        start_ts = min((float(c.get("start_ts") or 0.0) for c in captures
                        if c.get("start_ts") is not None), default=0.0)
        end_ts: float | None = None
        for c in captures:
            t = c.get("end_ts")
            if t is None:
                continue
            try:
                ft = float(t)
            except (TypeError, ValueError):
                continue
            if end_ts is None or ft > end_ts:
                end_ts = ft

        tg_name: str | None = next(
            (str(c.get("tg_name")) for c in captures if c.get("tg_name")),
            None,
        )
        transcript: str | None = next(
            (str(c.get("transcript")) for c in captures if c.get("transcript")),
            None,
        )

        # Pick best audio URL by max(SNR), then max(RSSI), then first non-empty.
        # We use a stable sort with a (-snr, -rssi, host) key so ties resolve
        # deterministically across correlators.
        def _audio_score(cap: dict) -> tuple:
            snr = cap.get("snr_db")
            rssi = cap.get("rssi_db")
            try:
                snr_v = float(snr) if snr is not None else float("-inf")
            except (TypeError, ValueError):
                snr_v = float("-inf")
            try:
                rssi_v = float(rssi) if rssi is not None else float("-inf")
            except (TypeError, ValueError):
                rssi_v = float("-inf")
            # higher is better — invert for ascending sort
            return (-snr_v, -rssi_v, str(cap.get("source_host") or ""))

        url_candidates = sorted(
            (c for c in captures if c.get("audio_url")),
            key=_audio_score,
        )
        best_audio_url = url_candidates[0]["audio_url"] if url_candidates else None

        # Sort hosts for deterministic equality across correlators.
        # Two correlators that received captures in different orders MUST
        # produce identical canonical records — otherwise the "multiple
        # correlators converge" architectural claim breaks.
        seen_hosts: set[str] = set()
        for c in captures:
            h = c.get("source_host")
            if h:
                seen_hosts.add(h)
        hosts = sorted(seen_hosts)

        canonical = {
            "nac": nac,
            "wacn": wacn,
            "tgid": tgid,
            "source_rid": source_rid,
            "ts_bucket": ts_bucket,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "tg_name": tg_name,
            "transcript": transcript,
            "best_audio_url": best_audio_url,
            "capturing_nodes": len(hosts),
            "capturing_hosts": hosts,
        }
        return {
            "canonical_key": key,
            "canonical_call": canonical,
            "captures": captures,
        }

    def recent_canonical(self, since_s: float = 300.0) -> list[dict]:
        """List canonical records whose ``start_ts`` is within the last
        ``since_s`` seconds, newest first. Useful for the API."""
        cutoff = time.time() - since_s
        out: list[dict] = []
        with self._lock:
            keys = list(self._buckets.keys())
        for key in keys:
            rec = self.get_canonical(key)
            if rec is None:
                continue
            if rec["canonical_call"]["start_ts"] >= cutoff:
                out.append(rec)
        out.sort(key=lambda r: r["canonical_call"]["start_ts"], reverse=True)
        return out

    def stats(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "source_host": self._source_host,
                "buckets": len(self._buckets),
                "captures": sum(len(b) for b in self._buckets.values()),
                "subscribed": self._subscribed,
            }

    # ---- mqtt lifecycle -------------------------------------------------

    def start(self, mqtt_client,
              on_canonical: Callable[[str, dict], None] | None = None) -> bool:
        """Begin subscribing to ``scanpi/+/op25/call/#`` on ``mqtt_client``.

        ``mqtt_client`` must be a connected (or in-the-process-of-connecting)
        ``paho.mqtt.client.Client`` instance. The caller owns its lifecycle
        — start() does not call ``loop_start()`` on it.

        Each incoming message decodes the payload, calls ``add_capture``,
        and if the capture count for that key changed, invokes
        ``on_canonical(canonical_key, canonical_record)`` so the caller
        can republish the merged record. Returns True on success.

        Failures (bad client, subscribe rejected) are logged and the
        correlator is left disabled — never raises.
        """
        if self._running:
            log.warning("Correlator.start() called twice; ignoring")
            return True
        self._on_canonical = on_canonical
        self._client = mqtt_client
        try:
            mqtt_client.message_callback_add(CALL_TOPIC_PATTERN,
                                              self._on_message)
            res = mqtt_client.subscribe(CALL_TOPIC_PATTERN, qos=0)
            # paho subscribe returns (rc, mid) tuple in both v1 and v2.
            rc = res[0] if isinstance(res, tuple) else getattr(res, "rc", 0)
            if rc != 0:
                log.warning("correlator subscribe rc=%s; disabling", rc)
                return False
            self._subscribed = True
            self._running = True
            log.info("correlator subscribed to %s", CALL_TOPIC_PATTERN)
            return True
        except Exception:   # noqa: BLE001 — broker can throw a dozen things
            log.exception("correlator subscribe failed; disabling")
            self._running = False
            return False

    def stop(self) -> None:
        """Tear down subscriptions. Safe to call when not started.

        Does NOT disconnect the client — that's the caller's responsibility
        because the same client may be shared with other consumers.
        """
        client = self._client
        if client is not None and self._subscribed:
            try:
                client.message_callback_remove(CALL_TOPIC_PATTERN)
            except Exception:   # noqa: BLE001
                log.debug("message_callback_remove failed", exc_info=True)
            try:
                client.unsubscribe(CALL_TOPIC_PATTERN)
            except Exception:   # noqa: BLE001
                log.debug("unsubscribe failed", exc_info=True)
        self._subscribed = False
        self._running = False
        self._on_canonical = None
        self._client = None

    def is_running(self) -> bool:
        return self._running

    # ---- internals ------------------------------------------------------

    def _on_message(self, client, userdata, msg):
        """paho callback — runs on paho's network thread.

        Must never raise. We decode the payload, derive the canonical key,
        record the capture, and (if the capture count changed) hand a
        merged record to ``on_canonical``.
        """
        try:
            raw = msg.payload
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="replace")
            try:
                call = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                log.debug("correlator: non-JSON payload on %s; skipping",
                          msg.topic)
                return
            if not isinstance(call, dict):
                return
            # Backfill source_host from the topic if the publisher didn't
            # include it — the topic is the authoritative provenance signal.
            if not call.get("source_host"):
                try:
                    # scanpi/<host>/op25/call/<call_id>
                    parts = msg.topic.split("/", 2)
                    if len(parts) >= 2 and parts[0] == "scanpi":
                        call["source_host"] = parts[1]
                except Exception:   # noqa: BLE001
                    pass
            # Backfill call_id from the topic too — likewise authoritative.
            if call.get("call_id") is None:
                try:
                    parts = msg.topic.rsplit("/", 1)
                    if len(parts) == 2 and parts[1].isdigit():
                        call["call_id"] = int(parts[1])
                except Exception:   # noqa: BLE001
                    pass
        except Exception:   # noqa: BLE001 — paho thread must not crash
            log.exception("correlator _on_message: decoding failed")
            return

        try:
            with self._lock:
                pre_count = len(self._buckets.get(self.canonical_key(call)) or [])
            key = self.add_capture(call)
            with self._lock:
                post_count = len(self._buckets.get(key) or [])
            if self._on_canonical and post_count != pre_count:
                rec = self.get_canonical(key)
                if rec is not None:
                    try:
                        self._on_canonical(key, rec)
                    except Exception:   # noqa: BLE001
                        log.exception("on_canonical callback raised; ignoring")
        except Exception:   # noqa: BLE001
            log.exception("correlator _on_message: correlate failed")


# ---------------------------------------------------------------- helpers used by app_v3


def make_local_mqtt_client(client_id_prefix: str = "scanpi-correlator",
                           host: str = "localhost",
                           port: int = 1883,
                           keepalive: int = 60):
    """Create and connect a paho-mqtt v2 client to a local broker.

    Returns the connected client with ``loop_start()`` already called, or
    ``None`` if paho-mqtt isn't installed / connect failed. Used by
    app_v3.py to wire the correlator into the FastAPI startup path.

    The caller is responsible for ``client.loop_stop(); client.disconnect()``
    at shutdown.
    """
    try:
        import paho.mqtt.client as mqtt  # type: ignore
    except ImportError:
        log.warning("paho-mqtt not installed — correlator disabled")
        return None
    cid = f"{client_id_prefix}-{uuid.uuid4().hex[:6]}"
    # paho-mqtt v2: pin to v1 callbacks (matches alerts/publisher.py). Fall
    # back to the v1 constructor signature if we're on an older release.
    try:
        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
            client_id=cid,
            clean_session=True,
        )
    except AttributeError:
        client = mqtt.Client(client_id=cid, clean_session=True)
    try:
        client.connect(host, port, keepalive=keepalive)
        client.loop_start()
        return client
    except Exception as e:   # noqa: BLE001
        log.warning(
            "correlator mqtt connect to %s:%d failed: %s — correlator disabled",
            host, port, e,
        )
        try:
            client.loop_stop()
        except Exception:   # noqa: BLE001
            pass
        return None


def publish_canonical(client, source_host: str, canonical_key: str,
                       record: dict) -> bool:
    """Helper that publishes a canonical record back on
    ``scanpi/<source_host>/op25/canonical_call/<canonical_key>``.

    Uses :func:`scanpi.mqtt_topics.publish` so the source-tag prefix is
    consistent and the legacy-shim still mirrors during the transition.
    Returns True if the publish was queued. Logs and returns False on
    failure — never raises.
    """
    from ..mqtt_topics import publish as _publish
    if client is None:
        return False
    try:
        # canonical_key contains colons but no slashes, so it's safe in a
        # topic segment without further escaping.
        suffix = CANONICAL_TOPIC_SUFFIX_PREFIX + canonical_key
        body = json.dumps(record, ensure_ascii=False, default=str)
        info = _publish(client, suffix, body, qos=0)
        rc = getattr(info, "rc", 0)
        return rc == 0
    except Exception:   # noqa: BLE001
        log.exception("publish_canonical failed; continuing")
        return False
