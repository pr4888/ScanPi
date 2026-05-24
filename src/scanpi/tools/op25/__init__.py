"""P25 Trunking tool — wraps OP25 multi_rx.py + audio capture as a ScanPi Tool."""
from __future__ import annotations

import logging
import os
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from ...alerts import scan as scan_alerts
from ...notify import fire_webhook
from ...tools import Tool, ToolStatus
from ...retention import RetentionConfig, RetentionManager
from ... import mqtt_topics as _mqtt_topics
from ..gmrs import _serve_file_with_range  # reuse range-aware audio serving
from ..gmrs.transcriber import TranscribeJob, TranscriptionWorker
from .anomaly import BurstDetector
from .bridge import ActiveCall, OP25Bridge, BridgeConfig
from .channels import classify, load_talkgroups
from .db import OP25DB
from .publisher import CallPublisher, CallPublisherConfig
from .anomaly import BurstDetector
# Watchdog logic lives in its own module so tests can exercise it without
# pulling in fastapi or the decoder bridge.  Re-export for back-compat.
from .watchdog import (  # noqa: F401 — public re-exports
    evaluate_watchdog,
    silence_threshold_s as _silence_threshold_s,
)

log = logging.getLogger(__name__)


class OP25Tool(Tool):
    id = "op25"
    name = "P25 Trunking"
    description = "Listen to trunked P25 systems (police/fire/EMS) via OP25 + whisper transcription"
    needs_sdr = True

    def __init__(self, config: dict | None = None):
        super().__init__(config)
        cfg = self.config
        data_dir = Path(cfg.get("data_dir", Path.home() / "scanpi"))
        self._db_path = data_dir / "op25.db"
        self._audio_dir = data_dir / "op25_audio"
        self._log_path = data_dir / "logs" / "op25.log"
        self._log_path.parent.mkdir(parents=True, exist_ok=True)

        self._op25_dir = Path(cfg.get(
            "op25_dir",
            Path.home() / "op25" / "op25" / "gr-op25_repeater" / "apps",
        ))
        self._config_json = str(cfg.get("op25_config", "clmrn_cfg.json"))
        self._tg_tsv_rel = str(cfg.get("talkgroups_tsv", "clmrn_talkgroups.tsv"))
        # OP25 sends decoded voice to the channel's `destination` UDP port.
        # clmrn_cfg.json uses 2345; override via config if your setup differs.
        self._udp_port = int(cfg.get("udp_port", 2345))

        self._bridge_cfg = BridgeConfig(
            op25_dir=self._op25_dir,
            config_json=self._config_json,
            log_path=self._log_path,
            audio_dir=self._audio_dir,
            udp_port=self._udp_port,
        )
        # Open DB immediately so historical reads work before/after start().
        self._db: OP25DB = OP25DB(self._db_path)
        self._db.connect()
        self._bridge: OP25Bridge | None = None
        self._transcriber: TranscriptionWorker | None = None
        self._talkgroups: dict[int, dict] = {}
        self._retention: RetentionManager | None = None
        self._max_age_days = float(cfg.get("max_age_days", 7.0))
        self._max_total_mb = float(cfg.get("max_total_mb", 1024.0))
        self._webhook_url = cfg.get("webhook_url") or os.environ.get("SCANPI_WEBHOOK_URL", "")
        self._public_base = cfg.get("public_base_url") or os.environ.get("SCANPI_PUBLIC_URL", "")

        # ---------------------------------------------------------------- federation publisher
        # Publish finalized calls on scanpi/<host>/op25/call/<call_id> so a
        # cross-node correlator (federation/correlator.py) can dedupe calls
        # picked up by multiple ScanPis. Best-effort: if mosquitto is down or
        # paho-mqtt isn't installed the publisher silently no-ops.
        try:
            from ...profile import get as _profile_get
            _audio_url_base = str(_profile_get("federation.audio_url_base", "") or "")
            _web_port = int(_profile_get("federation.web_port", 0) or 0) or int(
                cfg.get("web_port", 8080)
            )
        except Exception:
            _audio_url_base = str(cfg.get("federation_audio_url_base", "") or "")
            _web_port = int(cfg.get("web_port", 8080))
        # Pin NAC/WACN/SYSID for this OP25 instance. None of these are
        # currently captured per-call by the OP25 bridge — they're system
        # identifiers that apply to every call on this control channel.
        # TODO(architecture-vision #1 follow-up): plumb identify_p25_system()
        # output through here so the correlator key reflects multi-system setups.
        self._fed_nac = str(cfg.get("nac", "") or "").strip()
        self._fed_wacn = str(cfg.get("wacn", "") or "").strip()
        self._fed_sysid = str(cfg.get("sysid", "") or "").strip()
        self._call_publisher = CallPublisher(CallPublisherConfig.from_env(
            audio_url_base=_audio_url_base,
            web_port=_web_port,
        ))

        # ---------------------------------------------------------------- anomaly detector
        # Per-TG Poisson burst detector (docs/architecture-vision.md §3 #4).
        # State persists across restarts so the 7-day EMA baseline survives
        # reboots. Loaded eagerly so the first close_call after startup has
        # a real baseline to compare against.
        self._anomaly = BurstDetector(
            state_path=data_dir / "op25_anomaly_baseline.json",
            autoload=True,
        )
        # MQTT — best-effort, lazy-init. Burst alerts are published via
        # this client, but the detector + DB write still work without it.
        # Note: this is the BurstDetector's own MQTT client, separate from
        # the CallPublisher above. Could be consolidated later.
        self._mqtt_client = None
        self._mqtt_url = cfg.get("mqtt_url") or os.environ.get("SCANPI_MQTT_URL", "mqtt://localhost:1883")
        self._mqtt_connect_attempted = False

    # --- lifecycle ------------------------------------------------------

    def start(self) -> None:
        if not self._op25_dir.exists():
            raise RuntimeError(
                f"OP25 not found at {self._op25_dir} — install per "
                "https://github.com/boatbod/op25 before activating this tool"
            )
        orphaned = self._db.orphan_cleanup()
        if orphaned:
            log.info("cleaned %d orphan p25_calls from prior run", orphaned)

        # Load talkgroups (best-effort)
        tg_path = self._op25_dir / self._tg_tsv_rel
        self._talkgroups = load_talkgroups(tg_path)
        log.info("loaded %d talkgroups from %s", len(self._talkgroups), tg_path)

        # Migration: retroactive keyword alert scan on already-transcribed
        # calls that were captured before the alert system existed.
        unscanned = self._db.conn.execute(
            "SELECT id, transcript FROM p25_calls "
            "WHERE transcript IS NOT NULL AND transcript_status = 'ok' "
            "AND alert_kind IS NULL"
        ).fetchall()
        flagged = 0
        for row in unscanned:
            kind, match = scan_alerts(row["transcript"])
            if kind:
                self._db.conn.execute(
                    "UPDATE p25_calls SET alert_kind = ?, alert_match = ? WHERE id = ?",
                    (kind, match, row["id"]),
                )
                flagged += 1
        if unscanned:
            log.info("retroactive alert scan: %d rows, %d flagged", len(unscanned), flagged)

        # Migration: earlier versions wrote priority ('1','2',...) into the
        # category column. Re-classify any rows whose category is a plain
        # number or empty using the current tg_name + classifier.
        bad = self._db.conn.execute(
            "SELECT id, tgid, tg_name, category FROM p25_calls "
            "WHERE category IS NULL OR category = '' OR category GLOB '[0-9]*'"
        ).fetchall()
        if bad:
            for row in bad:
                name = row["tg_name"] or ""
                tg = self._talkgroups.get(row["tgid"])
                new_cat = (tg or {}).get("category") or classify(name)
                self._db.conn.execute(
                    "UPDATE p25_calls SET category = ? WHERE id = ?",
                    (new_cat, row["id"]),
                )
            log.info("re-classified %d legacy rows with bad category", len(bad))

        self._bridge = OP25Bridge(
            self._bridge_cfg,
            on_call_open=self._open_call,
            on_call_close=self._close_call,
        )
        self._bridge.start()

        # Audio retention / disk budget
        self._retention = RetentionManager(
            RetentionConfig(
                audio_dir=self._audio_dir,
                max_age_days=self._max_age_days,
                max_total_mb=self._max_total_mb,
            ),
            on_deleted=self._on_clips_deleted,
        )
        self._retention.start()

        # Federation call publisher — independent of transcription.
        try:
            self._call_publisher.start()
        except Exception:
            log.exception("op25 federation call publisher failed to start; continuing")

        # Transcription — reuse GMRS worker pattern
        if bool(self.config.get("transcribe", True)):
            model_dir = Path(self.config.get(
                "whisper_model_dir",
                self._audio_dir.parent / "models",
            ))
            model_dir.mkdir(parents=True, exist_ok=True)
            self._transcriber = TranscriptionWorker(
                on_result=self._on_transcribe_result,
                model_name=str(self.config.get("whisper_model", "tiny.en")),
                model_dir=model_dir,
            )
            self._transcriber.start()

    def stop(self) -> None:
        """Stop the live capture pipeline but keep the DB open so
        historical calls remain browsable via the API while the tool
        is idle (user may swap back, or just want to view yesterday's
        data while the other tool holds the SDR).
        """
        if self._transcriber is not None:
            try: self._transcriber.stop()
            except Exception: log.exception("transcriber stop failed")
            self._transcriber = None
        if self._retention is not None:
            try: self._retention.stop()
            except Exception: log.exception("retention stop failed")
            self._retention = None
        if self._bridge is not None:
            try: self._bridge.stop()
            except Exception: log.exception("bridge stop failed")
            self._bridge = None
        try:
            self._call_publisher.stop()
        except Exception:
            log.exception("op25 federation call publisher stop failed")
        if self._mqtt_client is not None:
            try:
                self._mqtt_client.loop_stop()
                self._mqtt_client.disconnect()
            except Exception:
                log.debug("op25 mqtt disconnect raised", exc_info=True)
            self._mqtt_client = None
        # Persist anomaly state one last time — add_call saves opportunistically
        # but a clean stop guarantees we don't lose the last few minutes.
        try:
            self._anomaly.save()
        except Exception:
            log.exception("anomaly save on stop failed")
        # DB stays open — historical reads still work while idle.

    def _on_clips_deleted(self, paths: list[str]):
        """Null out clip_path for rows whose WAV was pruned."""
        if not self._db or not paths:
            return
        # SQLite IN (...) with parameter list
        placeholders = ",".join("?" * len(paths))
        try:
            self._db.conn.execute(
                f"UPDATE p25_calls SET clip_path = NULL WHERE clip_path IN ({placeholders})",
                paths,
            )
        except Exception:
            log.exception("failed to null out deleted clip_paths in DB")

    # --- callbacks from bridge -----------------------------------------

    def _open_call(self, ac: ActiveCall) -> int:
        tg = self._talkgroups.get(ac.tgid)
        name = tg["name"] if tg else f"TG-{ac.tgid}"
        category = tg["category"] if (tg and tg.get("category")) else classify(name)
        return self._db.open_call(ac.tgid, name, category, ac.rid, ac.freq_mhz, ac.start_ts)

    def _close_call(self, call_id: int, end_ts: float, clip_path: str | None):
        if self._db is None:
            return
        self._db.close_call(call_id, end_ts, clip_path=clip_path)
        # Burst detection — per docs/architecture-vision.md §3 #4. Fed at
        # call finalize (not open) so the per-TG rate reflects completed
        # traffic. Best-effort; never blocks call closure.
        try:
            row = self._db.conn.execute(
                "SELECT tgid, tg_name FROM p25_calls WHERE id = ?", (call_id,),
            ).fetchone()
            if row and row["tgid"] is not None:
                tgid = int(row["tgid"])
                self._anomaly.add_call(tgid, end_ts)
                burst = self._anomaly.check_burst(tgid)
                if burst:
                    self._handle_burst(call_id, tgid, row["tg_name"], burst, end_ts)
        except Exception:
            log.exception("burst detection failed for call %d", call_id)

        if clip_path and self._transcriber is not None:
            from ...profile import active_transcription_target
            target = active_transcription_target()
            if target in ("all", "op25"):
                self._db.set_transcript(call_id, None, "pending")
                self._transcriber.submit(TranscribeJob(
                    event_id=call_id,
                    clip_path=clip_path,
                    channel=0,
                ))
            else:
                self._db.set_transcript(call_id, None, "skipped")
        # Federation publish — emit the call event for cross-node correlation.
        # The transcript may not be ready yet; _on_transcribe_result re-emits
        # with the transcript appended once whisper finishes.
        try:
            self._publish_federation_call(call_id)
        except Exception:
            log.exception("federation publish (close) failed for call %d", call_id)

    def _handle_burst(self, call_id: int, tgid: int, tg_name: str | None,
                       burst: dict, end_ts: float) -> None:
        """Surface a burst alert: DB row update + MQTT publish.

        DB write is the durable record; MQTT publish is the live fanout
        (federation peers / NUC ranker subscribe). Failures are logged
        but never raised — burst alerts are noisy good-to-have data,
        not a critical signal.
        """
        log.warning(
            "anomaly BURST tgid=%d (%s) current=%d baseline=%.2f severity=%s",
            tgid, tg_name or "?", burst.get("current_15min"),
            burst.get("baseline_15min", 0.0), burst.get("severity"),
        )
        # Stamp the alert on the DB row so the dashboard's existing
        # alerts panel + alert_counts queries surface it without schema
        # changes. We DON'T overwrite a pre-existing alert_kind (e.g.
        # "fire" from transcript scan) — keyword wins, burst is added
        # as alert_match suffix for visibility.
        try:
            existing = self._db.conn.execute(
                "SELECT alert_kind, alert_match FROM p25_calls WHERE id = ?",
                (call_id,),
            ).fetchone()
            if existing and not existing["alert_kind"]:
                match = f"current={burst.get('current_15min')}/baseline={burst.get('baseline_15min')}"
                self._db.conn.execute(
                    "UPDATE p25_calls SET alert_kind = ?, alert_match = ? WHERE id = ?",
                    ("burst", match, call_id),
                )
        except Exception:
            log.exception("burst alert DB stamp failed")

        # Publish best-effort. The publish suffix is `alerts/anomaly/op25/<tgid>`
        # per the spec; mqtt_topics.publish prepends `scanpi/<host>/`.
        client = self._mqtt_get_or_connect()
        if client is None:
            return
        payload = {
            "severity": burst.get("severity"),
            "tgid": tgid,
            "tg_name": tg_name,
            "current_15min": burst.get("current_15min"),
            "baseline_15min": burst.get("baseline_15min"),
            "z_score": burst.get("z_score"),
            "ts": end_ts,
        }
        suffix = f"alerts/anomaly/op25/{tgid}"
        try:
            import json as _json
            _mqtt_topics.publish(
                client, suffix, _json.dumps(payload),
                qos=1, retain=False,
            )
        except Exception:
            log.exception("burst alert MQTT publish failed")

    def _mqtt_get_or_connect(self):
        """Lazy paho client connect — once per process lifetime.

        We don't reconnect on disconnect (the alerts publisher already
        runs a heavier-weight reconnect loop; burst alerts are not the
        critical pipeline). Returns None silently if paho isn't installed
        or the broker is unreachable.
        """
        if self._mqtt_client is not None:
            return self._mqtt_client
        if self._mqtt_connect_attempted:
            return None
        self._mqtt_connect_attempted = True
        try:
            import paho.mqtt.client as mqtt  # type: ignore
            from urllib.parse import urlparse
            u = urlparse(self._mqtt_url)
            host = u.hostname or "localhost"
            port = u.port or 1883
            try:
                client = mqtt.Client(
                    callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
                    client_id="scanpi-op25-anomaly",
                    clean_session=True,
                )
            except AttributeError:
                client = mqtt.Client(client_id="scanpi-op25-anomaly", clean_session=True)
            if u.username:
                client.username_pw_set(u.username, u.password or "")
            client.connect(host, port, keepalive=60)
            client.loop_start()
            self._mqtt_client = client
            log.info("op25 anomaly MQTT publisher connected to %s:%d", host, port)
            return client
        except Exception:
            log.info("op25 anomaly MQTT publisher unavailable (will skip publishes)",
                     exc_info=True)
            return None

    def _on_transcribe_result(self, call_id: int, text: str | None, status: str):
        if self._db is None:
            return
        alert_kind, alert_match = (scan_alerts(text) if status == "ok" else (None, None))
        try:
            self._db.set_transcript(call_id, text, status,
                                     alert_kind=alert_kind, alert_match=alert_match)
        except Exception:
            log.exception("failed to write transcript for call %d", call_id)
        # Federation re-publish with the transcript now attached. Idempotent
        # at the correlator (dedupes by (source_host, call_id)).
        try:
            self._publish_federation_call(call_id)
        except Exception:
            log.exception("federation publish (post-transcribe) failed for call %d", call_id)
        if alert_kind:
            log.warning("🚨 ALERT ch=op25 call=%d kind=%s match=%r text=%r",
                        call_id, alert_kind, alert_match, (text or "")[:100])
            # Fire webhook notification if configured.
            if self._webhook_url:
                row = self._db.conn.execute(
                    "SELECT tgid, tg_name, category, freq_mhz, start_ts, clip_path "
                    "FROM p25_calls WHERE id = ?", (call_id,),
                ).fetchone()
                if row:
                    clip_url = None
                    if row["clip_path"] and self._public_base:
                        clip_url = f"{self._public_base.rstrip('/')}/tools/op25/api/clip/{call_id}"
                    fire_webhook(self._webhook_url, {
                        "tool": "op25",
                        "event_type": "alert",
                        "alert_kind": alert_kind,
                        "alert_match": alert_match,
                        "tgid": row["tgid"],
                        "tg_name": row["tg_name"],
                        "category": row["category"],
                        "freq_mhz": row["freq_mhz"],
                        "transcript": text,
                        "timestamp": row["start_ts"],
                        "clip_url": clip_url,
                    })

    # --- federation publish --------------------------------------------

    def _publish_federation_call(self, call_id: int) -> bool:
        """Emit a finalized call to ``scanpi/<host>/op25/call/<call_id>``
        for the cross-node correlator.

        Reads the call's current state from the DB and packs it into the
        payload schema expected by federation.correlator. Best-effort:
        any failure is logged and swallowed.
        """
        if self._db is None:
            return False
        try:
            row = self._db.get_call(call_id)
        except Exception:
            log.exception("federation publish: failed to read call %d", call_id)
            return False
        if not row:
            return False
        # Audio URL must be peer-reachable (see publisher.py module doc).
        audio_url = None
        if row.get("clip_path"):
            audio_url = self._call_publisher.audio_url_for(call_id)
        payload: dict = {
            "source_host": socket.gethostname(),
            "call_id": call_id,
            # System identity. NAC/WACN/SYSID are not currently persisted
            # per-call by the bridge — they're system-level identifiers.
            # The correlator key tolerates missing values (collapses to "0")
            # so single-system multi-node deployments still dedupe correctly.
            "nac": self._fed_nac,
            "wacn": self._fed_wacn,
            "sysid": self._fed_sysid,
            "tgid": row.get("tgid"),
            "tg_name": row.get("tg_name"),
            "category": row.get("category"),
            "source_rid": row.get("rid"),
            "freq_mhz": row.get("freq_mhz"),
            "start_ts": row.get("start_ts"),
            "end_ts": row.get("end_ts"),
            "duration_s": row.get("duration_s"),
            "transcript": row.get("transcript"),
            "transcript_status": row.get("transcript_status"),
            "alert_kind": row.get("alert_kind"),
            "alert_match": row.get("alert_match"),
            "clip_path": row.get("clip_path"),
            "audio_url": audio_url,
            # rssi_db / snr_db: the OP25 bridge does not currently expose
            # per-call signal quality. If/when bridge.py grows fields like
            # snapshot()['active_calls'][i]['snr_db'], plumb them through
            # here so the correlator can pick best_audio_url by max(SNR).
        }
        return self._call_publisher.publish_call(call_id, payload)

    # --- status / summary -----------------------------------------------

    def status(self) -> ToolStatus:
        running = self._bridge is not None
        last = self._db.last_call_end_ts() if self._db else None
        healthy = True
        if running and self._bridge:
            snap = self._bridge.snapshot()
            # Health: decoder running + recent activity (or just started)
            if not snap.get("running"):
                healthy = False
                msg = "decoder died — watchdog will respawn"
            else:
                active = snap.get("active_calls") or []
                msg = f"active calls: {len(active)}"
                if snap.get("cc_freq_mhz"):
                    msg += f" · cc {snap['cc_freq_mhz']:.5f} MHz"
                # If a call is in-flight or has just opened, treat that as
                # the most recent activity — clears a false-trip immediately
                # without waiting for the call to close + DB update.
                #   last  = max(last closed call's end_ts,
                #               any active call's start_ts)
                if active:
                    most_recent_active = max(c.get("start_ts", 0.0) for c in active)
                    if not last or most_recent_active > last:
                        last = most_recent_active
                # Time-of-day aware silence threshold + CC-hunting gate.
                # See evaluate_watchdog() docstring above for the rules.
                # Use the local clock (system tz) so "night" matches the
                # real human dispatch schedule on the Pi.
                healthy, suffix = evaluate_watchdog(
                    now_ts=time.time(),
                    last_call_ts=last,
                    started_at=snap.get("started_at"),
                    cc_hunting=bool(snap.get("cc_hunting")),
                )
                msg += suffix
                if snap.get("restart_count", 0) > 0:
                    msg += f" · restarts: {snap['restart_count']}"
        else:
            msg = "stopped"
        return ToolStatus(
            running=running, healthy=healthy,
            last_activity_ts=last,
            message=msg,
            extra={"op25_dir": str(self._op25_dir), "config": self._config_json,
                   "talkgroups_loaded": len(self._talkgroups)},
        )

    def summary(self) -> dict:
        if not self._db:
            return {"running": False}
        since = time.time() - 24 * 3600
        stats = self._db.talkgroup_stats(since_ts=since)
        top = stats[0] if stats else None
        # Latest transcribed call — tiny preview on the dashboard card
        preview = None
        preview_ts = None
        preview_tg = None
        row = self._db.conn.execute(
            "SELECT tg_name, transcript, end_ts FROM p25_calls "
            "WHERE transcript IS NOT NULL AND transcript_status = 'ok' "
            "ORDER BY end_ts DESC LIMIT 1"
        ).fetchone()
        if row:
            preview = row["transcript"]
            preview_ts = row["end_ts"]
            preview_tg = row["tg_name"]
        return {
            "running": True,
            "total_calls_24h": sum(s["call_count"] for s in stats),
            "active_tgs_24h": len(stats),
            "top_tg": top["tgid"] if top else None,
            "top_tg_name": top["tg_name"] if top else None,
            "top_count": top["call_count"] if top else 0,
            "last_activity_ts": self._db.last_call_end_ts(),
            "preview": preview,
            "preview_tg": preview_tg,
            "preview_ts": preview_ts,
            "alert_counts": self._db.alert_counts_24h(),
            "all_time_count": self._db.all_time_count(),
        }

    # --- helpers --------------------------------------------------------

    # Per-spec: priority 1-3 = "high" (1=dispatch, 2=tac, 3=interop), 4 =
    # service/utility / "low" — and unknown TGs default to 5 (normal) so
    # the UI sort + auto-advance behavior degrades gracefully.
    DEFAULT_PRIORITY = 5

    def _priority_for(self, tgid: int | None) -> int:
        if tgid is None:
            return self.DEFAULT_PRIORITY
        try:
            tg = self._talkgroups.get(int(tgid))
        except (TypeError, ValueError):
            return self.DEFAULT_PRIORITY
        if not tg:
            return self.DEFAULT_PRIORITY
        p = tg.get("priority")
        if not isinstance(p, int) or p < 1:
            return self.DEFAULT_PRIORITY
        return int(p)

    def _attach_priority(self, calls: list[dict]) -> list[dict]:
        """Enrich each call dict with `priority` from the talkgroups TSV.

        Joined at API time rather than persisted on the DB row so users can
        re-edit clmrn_talkgroups.tsv and have it take effect without a DB
        migration. The price is one dict lookup per call — cheap.
        """
        for c in calls:
            c["priority"] = self._priority_for(c.get("tgid"))
        return calls

    # --- API ------------------------------------------------------------

    def api_router(self):
        r = APIRouter()

        @r.get("/live")
        def live():
            if self._bridge is None:
                return {"running": False, "active_calls": []}
            snap = self._bridge.snapshot()
            # Decorate active calls with priority so the dashboard's
            # Now-Receiving block can shade by urgency too.
            for ac in snap.get("active_calls") or []:
                ac["priority"] = self._priority_for(ac.get("tgid"))
            return snap

        @r.get("/stats")
        def stats(hours: float = 24.0):
            if not self._db:
                return {"hours": hours, "talkgroups": []}
            since = time.time() - hours * 3600 if hours > 0 else 0.0
            return {"hours": hours, "talkgroups": self._db.talkgroup_stats(since_ts=since)}

        @r.get("/recent")
        def recent(limit: int = 50, tgid: int | None = None):
            if not self._db:
                return {"calls": []}
            if tgid is not None:
                rows = self._db.conn.execute(
                    "SELECT * FROM p25_calls WHERE tgid = ? "
                    "ORDER BY start_ts DESC LIMIT ?",
                    (tgid, limit),
                ).fetchall()
                calls = [dict(r) for r in rows]
                return {"calls": self._attach_priority(calls), "tgid": tgid}
            return {"calls": self._attach_priority(self._db.recent(limit))}

        @r.get("/talkgroups")
        def talkgroups():
            return {"count": len(self._talkgroups),
                    "talkgroups": list(self._talkgroups.values())}

        @r.get("/clip/{call_id}")
        def clip(call_id: int, request: Request):
            if not self._db:
                raise HTTPException(404, "db offline")
            row = self._db.conn.execute(
                "SELECT clip_path FROM p25_calls WHERE id = ?", (call_id,),
            ).fetchone()
            if not row or not row["clip_path"] or not os.path.exists(row["clip_path"]):
                raise HTTPException(404, "clip not found")
            # Browsers can't play 8kHz WAV (P25's native rate) cleanly — most
            # only handle >=16kHz, and 8kHz comes through tinny / distorted.
            # Transcode to 48kHz mono on first request; cache alongside.
            #
            # Chain (.v3 — backed off from .v2 which used loudnorm+acompressor
            # and produced audible "clip then restart" artifacts on short
            # clips because the true-peak limiter slammed transients):
            #   - soxr resampler for clean 8k→48k upsample
            #   - 200-3400 Hz bandpass (classic telephone band — matches
            #     the IMBE codec's actual modeled range without clipping
            #     real voice content)
            #   - volume=2.0 — gentle boost (vs original .v1 chain's 3.0,
            #     which still let true peaks brush 0 dBFS)
            # No compressor, no loudnorm. They smooth call-to-call loudness
            # but introduce pumping / start-clipping on sub-2-second calls.
            # Cache filename is .v3 so older .48k.wav and .v2.48k.wav caches
            # don't get served stale.
            src = Path(row["clip_path"])
            upsampled = src.with_suffix(".v3.48k.wav")
            if not upsampled.exists():
                try:
                    import subprocess
                    subprocess.run([
                        "ffmpeg", "-y", "-i", str(src), "-ac", "1",
                        "-af",
                        "aresample=48000:resampler=soxr:precision=28,"
                        "highpass=f=200,lowpass=f=3400,"
                        "volume=2.0",
                        "-ar", "48000", "-c:a", "pcm_s16le",
                        str(upsampled),
                    ], capture_output=True, timeout=10)
                except Exception:
                    pass  # fall through to original if ffmpeg missing
            served = upsampled if upsampled.exists() else src
            return _serve_file_with_range(str(served), "audio/wav", request)

        @r.get("/call/{call_id}")
        def call_detail(call_id: int):
            if not self._db:
                raise HTTPException(404, "db offline")
            c = self._db.get_call(call_id)
            if not c:
                raise HTTPException(404, "call not found")
            # Related recent calls on the same TG (for context)
            related = self._db.conn.execute(
                "SELECT id, start_ts, duration_s, transcript, transcript_status "
                "FROM p25_calls WHERE tgid = ? AND id != ? "
                "ORDER BY start_ts DESC LIMIT 10",
                (c["tgid"], call_id),
            ).fetchall()
            c["related"] = [dict(r) for r in related]
            return c

        @r.get("/search")
        def search(q: str = "", limit: int = 200):
            if not self._db:
                return {"q": q, "results": []}
            if not q:
                return {"q": q, "results": []}
            return {"q": q, "results": self._db.search(q, limit=limit)}

        @r.get("/phrases")
        def phrases(hours: int = 24, limit: int = 20):
            if not self._db:
                return {"hours": hours, "phrases": []}
            return {"hours": hours, "phrases": self._db.top_phrases(hours=hours, limit=limit)}

        @r.get("/alerts")
        def alerts(limit: int = 20):
            if not self._db:
                return {"alerts": [], "counts_24h": {}}
            return {
                "alerts": self._db.recent_alerts(limit),
                "counts_24h": self._db.alert_counts_24h(),
            }

        @r.get("/bursts")
        def bursts(hours: float = 1.0, limit: int = 20):
            """Recent anomaly-burst alerts — alert_kind='burst' rows.

            Feeds the dashboard's "Bursts (last hour)" panel — per
            docs/architecture-vision.md §3 #4 (Per-TG anomaly detector).
            Also returns the current detector snapshot so the panel can
            show "TG X is at 8 calls vs baseline 1.5".
            """
            if not self._db:
                return {"hours": hours, "bursts": [], "snapshot": {}}
            since = time.time() - max(0.0, hours) * 3600 if hours > 0 else 0.0
            try:
                rows = self._db.conn.execute(
                    "SELECT id, tgid, tg_name, start_ts, end_ts, alert_kind, alert_match "
                    "FROM p25_calls WHERE alert_kind = 'burst' AND start_ts >= ? "
                    "ORDER BY start_ts DESC LIMIT ?",
                    (since, max(1, int(limit))),
                ).fetchall()
                burst_rows = [dict(r) for r in rows]
            except Exception:
                log.exception("burst query failed")
                burst_rows = []
            return {
                "hours": hours,
                "bursts": burst_rows,
                "snapshot": self._anomaly.snapshot(),
            }

        @r.get("/hourly")
        def hourly(hours: int = 24):
            if not self._db:
                return {"hours": hours, "buckets": []}
            return {"hours": hours, "buckets": self._db.hourly_activity(hours=hours)}

        @r.get("/conversations")
        def conversations(hours: float = 24.0, gap: float = 45.0, limit: int = 50):
            """Group P25 calls into conversations by talkgroup + time proximity."""
            if not self._db:
                return {"conversations": [], "gap_s": gap}
            since = time.time() - hours * 3600 if hours > 0 else 0.0
            rows = self._db.conn.execute(
                "SELECT id, tgid, tg_name, category, rid, freq_mhz, "
                "start_ts, end_ts, duration_s, clip_path, transcript, "
                "transcript_status, alert_kind, alert_match "
                "FROM p25_calls WHERE start_ts >= ? ORDER BY tgid, start_ts",
                (since,),
            ).fetchall()
            calls_by_tg = {}
            for row in rows:
                tgid = row["tgid"]
                if tgid not in calls_by_tg:
                    calls_by_tg[tgid] = []
                calls_by_tg[tgid].append(dict(row))
            convos = []
            conv_id = 0
            for tgid, calls in calls_by_tg.items():
                current = [calls[0]]
                for c in calls[1:]:
                    prev_end = current[-1].get("end_ts") or current[-1]["start_ts"]
                    if c["start_ts"] - prev_end <= gap:
                        current.append(c)
                    else:
                        if len(current) >= 2:
                            first = current[0]
                            last_ev = current[-1]
                            last_end = last_ev.get("end_ts") or last_ev["start_ts"]
                            convos.append({
                                "id": "conv_" + str(conv_id),
                                "tgid": tgid,
                                "tg_name": first.get("tg_name") or "",
                                "category": first.get("category") or "other",
                                "start_ts": first["start_ts"],
                                "end_ts": last_end,
                                "duration_s": last_end - first["start_ts"],
                                "event_count": len(current),
                                "events": current,
                            })
                            conv_id += 1
                        current = [c]
                if len(current) >= 2:
                    first = current[0]
                    last_ev = current[-1]
                    last_end = last_ev.get("end_ts") or last_ev["start_ts"]
                    convos.append({
                        "id": "conv_" + str(conv_id),
                        "tgid": tgid,
                        "tg_name": first.get("tg_name") or "",
                        "category": first.get("category") or "other",
                        "start_ts": first["start_ts"],
                        "end_ts": last_end,
                        "duration_s": last_end - first["start_ts"],
                        "event_count": len(current),
                        "events": current,
                    })
                    conv_id += 1
            convos.sort(key=lambda x: x["end_ts"], reverse=True)
            return {"conversations": convos[:limit], "total": len(convos), "gap_s": gap}

        @r.get("/export.csv")
        def export_csv():
            import csv
            import io
            from fastapi.responses import Response as _R
            if not self._db:
                raise HTTPException(503, "db offline")
            rows = self._db.all_calls()
            fields = ["id", "tgid", "tg_name", "category", "rid", "freq_mhz",
                       "start_ts", "end_ts", "duration_s",
                       "clip_path", "transcript", "transcript_status"]
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            for row in rows:
                w.writerow({k: row.get(k, "") for k in fields})
            ts = time.strftime("%Y%m%d_%H%M%S")
            return _R(
                content=buf.getvalue(),
                media_type="text/csv",
                headers={"Content-Disposition": f'attachment; filename="op25_calls_{ts}.csv"'},
            )

        return r

    def page_html(self) -> str:
        return (Path(__file__).parent / "page.html").read_text(encoding="utf-8")
