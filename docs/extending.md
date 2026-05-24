# Extending ScanPi — adding a new tool

> Punch-list item #7 from `docs/architecture-vision.md`. Audience: anyone
> wanting to bolt a new sensor onto ScanPi — RTL_433 sub-GHz devices, a
> BME280 environmental sensor, a Frigate camera bridge, Meshtastic, ADS-B
> first-class, AIS, or anything else that emits events on a schedule.

ScanPi started as a radio-scanner platform but the `Tool` base class is
generic — nothing in it assumes radio. This doc covers the contract a
new tool implements and the conventions that let the dashboard, the SDR
coordinator, and the federation bus all treat it like a first-class
peer.

The big picture: **make the framework generic, ship companion packages
for sensor categories** (see `architecture-vision.md` §5). Core ScanPi
stays focused on radio + UI + federation; `scanpi-rtl433`,
`scanpi-sensors`, `scanpi-meshtastic`, `scanpi-frigate-bridge`, etc.,
each register their own `Tool` subclasses when installed.

---

## The `Tool` base class contract

Read `src/scanpi/tools/__init__.py` for the source of truth (~110 LOC,
fully readable). Every tool subclasses `Tool` and overrides the
abstract methods. Class attributes are read at registry time; instance
methods are called by the coordinator and FastAPI app.

### Required class attributes

| attribute | type | notes |
|---|---|---|
| `id` | `str` | URL slug. Must be unique. Used in `/tools/<id>/` and `/tools/<id>/api/*`. Conventionally matches the package folder name. |
| `name` | `str` | Human label for nav and dashboard. |
| `description` | `str` | One-line summary, shown on the dashboard card. |
| `needs_sdr` | `bool` | `True` if the tool holds an SDR (RTL-SDR, HackRF, YS1) exclusively while running. Defaults to `False`. |

### Required methods

```python
def start(self) -> None: ...
def stop(self) -> None: ...
def status(self) -> ToolStatus: ...
```

- `start()` spins up the backend (threads, subprocesses, flowgraphs).
  Called at boot for non-SDR tools (via
  `SdrCoordinator.start_non_sdr_tools()`), or on user activation for
  SDR-needing tools (via `SdrCoordinator.activate(id)`).
- `stop()` shuts everything down cleanly. Must be idempotent.
- `status()` returns a snapshot `ToolStatus(running, healthy,
  last_activity_ts, message, extra)`. Rendered on the dashboard.
  **Never raises** — catch broadly and report `healthy=False` instead.

### Optional methods

- `api_router()` — returns a `fastapi.APIRouter` mounted under
  `/tools/<id>/api/`. Return `None` if no HTTP routes.
- `page_html()` — returns the HTML body served at `/tools/<id>/`.
  Plain HTML + vanilla JS, no build step. Convention: load it from
  `tools/<id>/page.html` so it ships as package data.
- `summary()` — returns a small dict for the home dashboard widget
  (typical keys: `running`, `last_activity_ts`, plus tool-specific
  counters). Empty dict means no widget.

### Proposed convention: `sensor_kind`

Not in the base class yet — propose adding when the dashboard grows a
grouping UI:

```python
sensor_kind: str | None = None    # "radio" | "env" | "camera" | "mesh" | "adsb"
```

Use case: the dashboard's hamburger drawer can group tools by kind
("Radio: GMRS, OP25, HackRF, YS1 / Environment: BME280 / Camera:
Frigate") instead of one flat nav. Existing tools default to `None`
(rendered ungrouped) until they opt in. Once 3+ non-radio tools land,
codify it on the base class.

---

## Interaction with `SdrCoordinator`

The coordinator (`src/scanpi/coordinator.py`) arbitrates SDR access
**per-device**:

- `needs_sdr=False` tools are always running — started at boot,
  stopped only at shutdown. No start/stop button on the dashboard.
- `needs_sdr=True` tools hold a specific physical SDR. One tool per
  `sdr_device_index` at a time; tools on different indexes run
  concurrently. Activating a new tool on an in-use device stops
  whatever was there.

`sdr_device_index` reads from `self.config["sdr_device"]` and defaults
to `0`. ScanPi conventionally uses:

| index | typical device |
|---|---|
| `0` | first RTL-SDR (GMRS) |
| `1` | second RTL-SDR (OP25) |
| `100` | YardStick One |
| `200` | HackRF One |

Non-radio tools should leave `needs_sdr=False`. A `BME280Tool`,
`Rtl433Tool` (uses its own RTL-SDR via the `rtl_433` subprocess, not
arbitrated through GR), `MeshtasticTool` (uses USB serial via
`meshtasticd`), and `FrigateBridge` (pure MQTT subscriber) all want
`needs_sdr=False`.

---

## The mosquitto / federation contract

Tools communicate with each other (and with peer ScanPis) through a
local `mosquitto` broker on `localhost:1883`. Every tool that emits
events should publish through the source-tagging helper:

```python
from scanpi.mqtt_topics import publish

publish(client, "your_tool/event_kind", payload_str_or_bytes,
        qos=1, retain=False)
```

`publish()` is a thin wrapper around `paho.mqtt.client.Client.publish`
that prepends `scanpi/<hostname>/` to the suffix. So
`"your_tool/event_kind"` becomes `scanpi/scanpi1/your_tool/event_kind`
on the wire. See `src/scanpi/mqtt_topics.py` and `docs/federation.md`.

Subscribers — own tool, sister tools, peer ScanPis — should use the
wildcard:

```python
client.subscribe("scanpi/+/your_tool/event_kind", qos=1)
```

`+` matches exactly one level (the hostname), so per-host topics still
demux cleanly. This is how `tools/alerts/` listens for events from
`tools/gmrs/` and `tools/op25/` both locally and across the LAN.

**Connection conventions:**

- Read the broker URL from config: `cfg.get("mqtt_url",
  os.environ.get("SCANPI_MQTT_URL", "mqtt://localhost:1883"))`.
- Treat MQTT as best-effort. If the broker is unreachable, keep
  recording locally and retry in the background — see
  `src/scanpi/tools/alerts/publisher.py` for the retry-loop pattern.
- Use `qos=1` for events that matter (alerts, calls), `qos=0` for
  high-volume telemetry (RSSI ticks, env sensor reads).

---

## Companion-package pattern

The architecture-vision doc commits ScanPi to a thin core plus
out-of-tree companion packages. The convention is to expose each
companion's tool class via Python entry-points:

```toml
# scanpi-sensors/pyproject.toml
[project]
name = "scanpi-sensors"
dependencies = ["scanpi>=0.4", "adafruit-circuitpython-bme280"]

[project.entry-points."scanpi.tools"]
bme280 = "scanpi_sensors.bme280:BME280Tool"
sds011 = "scanpi_sensors.sds011:SDS011Tool"
```

**Note on the loader:** as of v0.4, `src/scanpi/app_v3.py` registers
its built-in tools by hardcoded `registry.register(...)` calls inside
`run_v3()` (search lines 1550-1603). The entry-point discovery loop:

```python
from importlib.metadata import entry_points
for ep in entry_points(group="scanpi.tools"):
    try:
        cls = ep.load()
        registry.register(cls(config={"data_dir": str(data_dir)}))
    except Exception:
        log.exception("entry-point %s failed to load", ep.name)
```

— is **proposed but not yet implemented**. Until it lands, companion
packages can either patch `run_v3()` to add their `registry.register`
line, or ship a small thunk script that the user runs in place of
`scanpi-v3`. When the loader does land, the contract is: each entry
point points at a `Tool` subclass; the loader instantiates it with the
standard `data_dir` config; any exception is caught and logged so a
broken companion package can't take down the whole app.

---

## Tests live next to the tool

Convention from `tools/op25/test_watchdog.py` and
`tools/op25/test_priority.py`: tests live in the same package as the
code, named `test_*.py`. Run with:

```bash
python -m pytest src/scanpi/tools/<tool>/test_*.py -v
```

Keep tests hermetic — no real I2C reads, no real MQTT broker, no real
radio. Mock the hardware boundary and the MQTT client. For tools that
need a database, point at an in-memory sqlite (`sqlite3.connect(":memory:")`).

---

## Worked example: `MyEnvTool` (BME280 over I2C)

A minimal non-radio tool. Reads a BME280 every 30 s, publishes
`env/temperature` + `env/humidity` to mosquitto, exposes
`GET /tools/my_env/api/now` for the current reading. Pared down for
brevity; production code would add a tiny sqlite history table.

```python
# scanpi_sensors/bme280.py — lives in a companion package
from __future__ import annotations
import json, logging, os, threading, time
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter
from scanpi.tools import Tool, ToolStatus

log = logging.getLogger(__name__)


class BME280Tool(Tool):
    id = "my_env"
    name = "Environment"
    description = "Temperature + humidity from a BME280 over I2C"
    needs_sdr = False
    # sensor_kind = "env"   # propose-add per docs/extending.md

    POLL_INTERVAL_S = 30.0

    def __init__(self, config=None):
        super().__init__(config)
        cfg = self.config
        self.data_dir = Path(cfg.get("data_dir", Path.home() / "scanpi"))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._mqtt_url = cfg.get(
            "mqtt_url",
            os.environ.get("SCANPI_MQTT_URL", "mqtt://localhost:1883"),
        )
        self._latest = None
        self._stop = threading.Event()
        self._thread = None
        self._mqtt = None

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                         name="bme280")
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._mqtt is not None:
            try:
                self._mqtt.loop_stop(); self._mqtt.disconnect()
            except Exception:
                pass
            self._mqtt = None

    def status(self):
        if self._thread is None or not self._thread.is_alive():
            return ToolStatus(running=False, healthy=False, message="stopped")
        if self._latest is None:
            return ToolStatus(running=True, healthy=True,
                              message="waiting for first read")
        age = time.time() - self._latest["ts"]
        return ToolStatus(
            running=True,
            healthy=age < (self.POLL_INTERVAL_S * 3),
            last_activity_ts=self._latest["ts"],
            message=f"T={self._latest['temperature_c']:.1f}C "
                    f"RH={self._latest['humidity_pct']:.0f}%",
            extra={"reading_age_s": round(age, 1)},
        )

    def api_router(self):
        r = APIRouter()

        @r.get("/now")
        def now():
            return {"reading": self._latest}

        return r

    def summary(self):
        if self._latest is None:
            return {"running": True, "label": "waiting"}
        return {"running": True,
                "temperature_c": self._latest["temperature_c"],
                "humidity_pct": self._latest["humidity_pct"],
                "last_activity_ts": self._latest["ts"]}

    def _loop(self):
        # Lazy-import the hardware libs so the package loads on a dev box
        # without I2C / circuitpython installed.
        try:
            import board, busio
            from adafruit_bme280 import basic as bme280
            sensor = bme280.Adafruit_BME280_I2C(busio.I2C(board.SCL, board.SDA))
        except Exception:
            log.exception("BME280 hardware init failed — staying inert")
            return
        self._mqtt = self._connect_mqtt()
        while not self._stop.is_set():
            try:
                reading = {
                    "ts": time.time(),
                    "temperature_c": float(sensor.temperature),
                    "humidity_pct": float(sensor.relative_humidity),
                    "pressure_hpa": float(sensor.pressure),
                }
                self._latest = reading
                self._publish(reading)
            except Exception:
                log.exception("BME280 read failed")
            # Periodic stop check during sleep.
            for _ in range(int(self.POLL_INTERVAL_S)):
                if self._stop.is_set():
                    return
                time.sleep(1.0)

    def _connect_mqtt(self):
        try:
            import paho.mqtt.client as mqtt
            u = urlparse(self._mqtt_url)
            c = mqtt.Client(client_id=f"scanpi-{self.id}")
            c.connect(u.hostname or "localhost", u.port or 1883, keepalive=60)
            c.loop_start()
            return c
        except Exception:
            log.exception("MQTT connect failed — env publishes will no-op")
            return None

    def _publish(self, reading):
        if self._mqtt is None:
            return
        try:
            from scanpi.mqtt_topics import publish
            publish(self._mqtt, "env/temperature",
                    json.dumps({"ts": reading["ts"],
                                 "value_c": reading["temperature_c"]}),
                    qos=0)
            publish(self._mqtt, "env/humidity",
                    json.dumps({"ts": reading["ts"],
                                 "value_pct": reading["humidity_pct"]}),
                    qos=0)
        except Exception:
            log.exception("env publish failed")
```

What this gives the user:

- `GET /tools/my_env/api/now` — current reading as JSON.
- `scanpi/<hostname>/env/temperature` and `…/env/humidity` MQTT topics,
  auto-tagged with the source host so a federated peer can subscribe
  to `scanpi/+/env/temperature` and chart every node's reading.
- Dashboard widget showing the latest temperature and humidity.
- Health check that goes unhealthy if the sensor stops reporting.

---

## Don't-do list

- **Don't import heavy ML or hardware deps at module level.** Lazy-import
  inside the worker (`start()` or `_loop()`). Mirror the pattern in
  `src/scanpi/tools/gmrs/__init__.py` (lines 29-37) and
  `src/scanpi/tools/hackrf/flowgraph.py` (lines 175-181) — both
  defensive-import GR so a host without gnuradio can still load the
  rest of the framework.
- **Don't grab the SDR if `needs_sdr=False`.** The coordinator only
  arbitrates SDR-needing tools; a non-SDR tool that quietly opens an
  RTL-SDR will race with whatever the user activated.
- **Don't hardcode `mqtt://localhost:1883`.** Read it from `cfg`
  (then env, then default). Tests use isolated brokers; federated
  setups may reach the broker by hostname.
- **Don't write to a global path.** Use `cfg.get("data_dir",
  Path.home() / "scanpi")` and keep all output under that. Pi installs
  have read-only system paths and SD-card lifespan suffers from
  scattered writes.
- **Don't block `stop()`.** Use a `threading.Event` and join with a
  ~2 s timeout. The coordinator will move on and log if you hang, but
  your tool dies a less graceful death.
- **Don't raise from `status()`.** It's polled on the dashboard
  refresh path; an exception there breaks the whole status JSON.
- **Don't break federation.** Always publish through
  `scanpi.mqtt_topics.publish`, never hand-build the topic prefix.
  Otherwise your topics aren't source-tagged and federated subscribers
  can't tell which pi the event came from.
- **No build step.** Plain HTML + vanilla JS in `page.html`. No npm,
  no bundler, no TS.
- **No emojis in code or UI** unless the user explicitly asks for
  them (per `AGENT_CONTRACT.md`).

---

## See also

- `src/scanpi/tools/__init__.py` — base class + registry.
- `src/scanpi/coordinator.py` — SDR arbitration logic.
- `src/scanpi/mqtt_topics.py` — `publish()` + `topic()` helpers.
- `src/scanpi/tools/alerts/publisher.py` — best-effort MQTT publisher
  with retry; copy the pattern.
- `src/scanpi/tools/geo/__init__.py` — a non-SDR tool that polls peer
  DBs in read-only mode; template for fanning events out of other tools.
- `docs/federation.md` — federation tiers and the no-SPOF contract.
- `docs/architecture-vision.md` — companion-package roadmap (§5) and
  the four-week punch list this doc is item #7 of.
