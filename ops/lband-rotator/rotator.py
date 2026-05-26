#!/usr/bin/env python3
"""Generic L-band SDR rotator — adapts a single RTL-SDR across multiple
decoders by time-slicing. End users edit /etc/scanpi/lband-rotation.yaml
to add their own slots without touching code.

Each slot defines: name, freq, sample_rate, duration_min, cmd (the actual
decoder process), and optional mqtt_topic / log_path for output capture.

The rotator:
  1. Loads YAML config
  2. For each slot in order, kills any running decoder, launches the new one
  3. Sleeps duration_min, moves to next slot
  4. Cycles forever

Publishes current slot status to MQTT under {mqtt_root}/status so the fleet
dashboard knows which band/decoder is active right now.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

try:
    import yaml
except ImportError:
    print("FATAL: pyyaml not installed. apt install python3-yaml", file=sys.stderr)
    sys.exit(1)

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None   # MQTT publish becomes no-op if paho not installed

CONFIG_PATH = Path(os.environ.get("LBAND_CONFIG", "/etc/scanpi/lband-rotation.yaml"))
DEFAULT_CONFIG = {
    "rtl_device": 1,
    "mqtt_root": "scanpi/lband",
    "mqtt_broker": "localhost",
    "log_dir": "/var/log/lband",
    "slots": [],
}


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        print(f"FATAL: no config at {CONFIG_PATH}", file=sys.stderr)
        sys.exit(1)
    with CONFIG_PATH.open() as fh:
        cfg = yaml.safe_load(fh) or {}
    out = dict(DEFAULT_CONFIG)
    out.update(cfg)
    return out


def setup_mqtt(cfg: dict):
    if mqtt is None:
        return None
    try:
        c = mqtt.Client(client_id="lband-rotator")
        c.connect(cfg.get("mqtt_broker", "localhost"), 1883, keepalive=60)
        c.loop_start()
        return c
    except Exception as e:
        print(f"mqtt connect failed: {e} (publish disabled)", file=sys.stderr)
        return None


def publish_status(client, root: str, slot: dict, state: str):
    if client is None:
        return
    payload = {
        "ts": time.time(),
        "state": state,
        "slot_name": slot.get("name"),
        "freq_hz": slot.get("center_hz"),
        "duration_min": slot.get("duration_min"),
        "cmd": slot.get("cmd", "")[:200],
    }
    try:
        client.publish(f"{root}/status", json.dumps(payload), qos=0, retain=True)
    except Exception:
        pass


def run_slot(slot: dict, cfg: dict, mqtt_client) -> None:
    """Launch the slot's command, supervise for duration_min, then kill."""
    name = slot.get("name", "?")
    cmd = slot.get("cmd")
    duration_min = float(slot.get("duration_min", 60))
    log_dir = Path(cfg.get("log_dir", "/var/log/lband"))
    log_dir.mkdir(parents=True, exist_ok=True)
    logfile = log_dir / f"{name}.log"

    if not cmd:
        print(f"slot {name}: no cmd; skipping ({duration_min} min)", flush=True)
        publish_status(mqtt_client, cfg["mqtt_root"], slot, "skipped-no-cmd")
        time.sleep(duration_min * 60)
        return

    print(f"\n=== slot {name} | freq={slot.get('center_hz')} Hz | "
          f"duration={duration_min} min | log={logfile}", flush=True)
    publish_status(mqtt_client, cfg["mqtt_root"], slot, "starting")

    with logfile.open("a") as lf:
        lf.write(f"\n--- {time.ctime()} | starting slot {name} ---\n")
        lf.flush()
        proc = subprocess.Popen(
            cmd, shell=True, stdout=lf, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid,   # own process group so we can kill children
        )

    publish_status(mqtt_client, cfg["mqtt_root"], slot, "running")

    deadline = time.time() + duration_min * 60
    restart_count = 0
    MAX_RESTARTS = 3
    while time.time() < deadline:
        ret = proc.poll()
        if ret is not None:
            # Decoder died. Try a few restarts before giving up the slot.
            if restart_count < MAX_RESTARTS:
                restart_count += 1
                print(f"  slot {name}: decoder died (code={ret}), restart {restart_count}/{MAX_RESTARTS}",
                      flush=True)
                time.sleep(15)   # back off so USB/device gets a moment
                with logfile.open("a") as lf:
                    lf.write(f"\n--- {time.ctime()} | restart {restart_count} ---\n")
                    lf.flush()
                    proc = subprocess.Popen(
                        cmd, shell=True, stdout=lf, stderr=subprocess.STDOUT,
                        preexec_fn=os.setsid,
                    )
                continue
            else:
                # Give up on this slot but DON'T rotate — wait out the deadline.
                # This prevents rapid-fire cycling when a decoder is broken.
                remaining = deadline - time.time()
                print(f"  slot {name}: decoder failed {MAX_RESTARTS}x — idling rest of slot ({remaining/60:.1f} min)",
                      flush=True)
                publish_status(mqtt_client, cfg["mqtt_root"], slot, "failed-idling")
                time.sleep(max(remaining, 30))
                return
        time.sleep(5)

    # Stop the decoder
    print(f"  slot {name}: rotation deadline reached, stopping", flush=True)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        time.sleep(3)
        if proc.poll() is None:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        pass
    publish_status(mqtt_client, cfg["mqtt_root"], slot, "stopped")


def main():
    cfg = load_config()
    slots = cfg.get("slots") or []
    if not slots:
        print("FATAL: no slots configured", file=sys.stderr)
        sys.exit(1)

    print(f"lband-rotator: {len(slots)} slots, cycling forever", flush=True)
    print(f"config: {CONFIG_PATH}", flush=True)
    for s in slots:
        print(f"  - {s.get('name')}: {s.get('duration_min')} min @ "
              f"{s.get('center_hz')} Hz | cmd: {(s.get('cmd') or '')[:80]}",
              flush=True)

    mqtt_client = setup_mqtt(cfg)

    idx = 0
    while True:
        slot = slots[idx % len(slots)]
        try:
            run_slot(slot, cfg, mqtt_client)
        except KeyboardInterrupt:
            print("interrupted", flush=True)
            break
        except Exception as e:
            print(f"slot {slot.get('name')} failed: {e}", flush=True)
            time.sleep(10)
        idx += 1


if __name__ == "__main__":
    main()
