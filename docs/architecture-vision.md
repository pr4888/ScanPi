# ScanPi Architecture Vision — Multi-Node Mesh + NUC Aggregator

> Deep-research synthesis, 2026-05-24. Frames the next 4 weeks of work
> and the longer-term shape of the project as it grows from 3 nodes to
> a regional sensor mesh.

## Premise (user 2026-05-24)

> "ScanPi as multi-node regional sensor mesh… NUC may get a lot of same
> stuff and can filter through it, see what's better and how to improve
> but also learns and optimizes itself, picking the right stuff for
> people to have access… eventually when more nodes are added scanpi
> will get its own tailnet but for now this works."

Five questions explored:

1. Meshtastic integration
2. Regional multi-node antenna coverage
3. NUC as ML-filtering aggregator
4. Tailnet evolution
5. Scanpi as general-purpose neighborhood-sensor host

---

## 1. Meshtastic — recommended: `meshtasticd` + mosquitto bridge

`meshtasticd` runs as a daemon, talks to a USB-tethered Heltec WiFi LoRa
32 v3 or SPI LoRa hat, publishes packets to localhost mosquitto on
topics like `msh/<region>/<channel>/<msgtype>/<from>`. ScanPi subscribes
to `msh/#`, adapts text → alerts pipeline, position → geo Leaflet pins.
**Decouples the mesh radio's lifecycle from scanpi-v3** (the alternative
— `meshtastic-python` library as subprocess — couples them tightly).

New module layout:

```
profiles/sdrs/meshtastic.toml
src/scanpi/tools/meshtastic/
  __init__.py          # MeshtasticTool, needs_sdr=False
  daemon.py            # subprocess control of meshtasticd, healthcheck
  subscribe.py         # paho-mqtt subscribe to msh/# on local broker
  alerts_bridge.py     # msh text → alerts/matcher.py rule input
  geo_bridge.py        # msh positions → geo/ pins (TTL 30 min)
  api.py               # /tools/meshtastic/api/{nodes,recent,send}
  page.html            # nodes-on-map + recent text feed + send-from-UI
docs/meshtastic.md     # hat install + meshtasticd.conf example
```

Hardware: **Heltec WiFi LoRa 32 v3 on USB-C, ~$30** — cheapest, most
tested per Meshtastic hardware list. T-Beam heavier, Station G2 overkill
for a stationary node.

Also useful as opt-in companion: subscribe to the public
`mqtt.meshtastic.org:1883` firehose filtered to local geography → see
who's on mesh nearby without owning a radio. Not the primary path.

---

## 2. Regional multi-node correlation — the most undervalued open work

Three nodes today in/near Groton. Federation tier 1 is *designed* (`docs/federation.md`)
and the scaffolding is real (mDNS, mosquitto bridges, source-tagged
topics) but **cross-node call correlation isn't built yet** — and it's
both easier and more impactful than the codebase currently reflects.

### Two distinct correlation problems

**Per-call (P25 trunked)** has a real identity:
`(NAC, TGID, source_rid, ts_window_500ms)`. Two captures matching that
key within 500 ms = same call, with N capturing nodes. This is exactly
how rdio-scanner's "Multiple Sources" UI works and how OpenMHz federates.

```sql
-- canonical call
calls (
  call_key PRIMARY KEY,
  nac, tgid, source_rid,
  first_seen_ts,
  best_audio_url,        -- chosen by SNR
  capturing_nodes INT
)
-- one row per receiving node
captures (
  capture_id PRIMARY KEY,
  call_key REFERENCES calls,
  source_host,           -- which scanpi captured it
  audio_url,             -- peer-reachable URL (no proxying)
  rssi_db, snr_db,
  start_offset_ms        -- vs canonical
)
```

**Per-conventional-channel** (GMRS, fire, marine) has no canonical ID.
Three fallback heuristics, in order of accuracy:
1. Audio fingerprint (chromaprint, ~5 ms per audio second on Pi) —
   cosine >0.92 in ±2 s window = same TX
2. Transcript hamming distance — same words within 2 s = same TX
3. Accept N independent captures (fine for low-traffic conventional)

### What you can ACTUALLY do with multi-site captures

- **Decode confirmation**: both transcripts agree → high confidence;
  divergence → flag for review (`"shots fired"` vs `"shots flared"`)
- **Coverage attribution**: appears in node A but not B → transmitter is
  closer to A (1-bit boundary estimate, useful for GMRS source narrowing)
- **Coarse position via RSSI weighting** (3+ receivers): several-hundred-meter
  fix, not TDOA-quality but useful

**Cannot** do real TDOA position estimation without GPSDO time alignment
across nodes — Pi hardware can't deliver sub-microsecond timing.

### Implementation: distributed, no central correlator

Each node publishes to `scanpi/<source_host>/op25/call/<call_id>` with
full metadata + peer-reachable audio URL. A *correlator role* (any peer
can run it) subscribes to `scanpi/+/op25/call/#`, dedupes by canonical
key, republishes `scanpi/<correlator_host>/op25/canonical_call/<call_key>`
listing every contributing capture. **Multiple correlators arrive at
identical canonical records** because the key is deterministic — graph
naturally deduplicates.

```
src/scanpi/federation/correlator.py    NEW
  class Correlator:
    canonical_key(call) -> str
    coverage_estimate(captures) -> dict
src/scanpi/tools/op25/__init__.py     # add rssi, snr, audio_url to publish payload
src/scanpi/web/index.html              # multi-site badge + receiver-picker
                                       # à la rdio-scanner when capturing_nodes > 1
profiles/full.toml                     # [federation.correlator] enabled=true
                                       # — full distros opt in, pis stay listeners
```

---

## 3. NUC as ML-filtering aggregator — ship MVP, defer LLM

Current state: bge-small-en-v1.5 (384-d ONNX, CPU) is deployed on the
NUC indexing 7000+ transcripts. `alerts/matcher.py` runs 16 regex rules.
**No engagement signal is collected anywhere** — the UI star button is
localStorage-only.

### Four options ranked by MVP fit

| Option | Approach | Cost | Verdict |
|---|---|---|---|
| **(a) Embedding-similarity relevance** | User-starred calls → server stores embedding → score incoming as `max(cosine(embedding, flagged))` | ~5 ms per call (1 dot-product against ~500 anchors). Already-deployed model. | **Ship first** |
| **(b) Engagement signal** | Per-TG Beta posterior `Beta(α=plays, β=skips)`, Thompson-sample for exploration | Trivial. **Blocked by data collection** — UI doesn't emit play/skip events yet. | **Ship second** (instrument first) |
| **(c) Per-TG anomaly burst** | EMA baseline `λ_TG = mean calls/15min`; flag `> λ + 3·sqrt(λ)` | O(N_TGs)/15min, trivial | **Ship third** (one afternoon) |
| **(d) LLM-rerank vs current events** | Embed news feed, rerank tail of call list | Same model cost. Small embedding models miss world-knowledge inference. | **Defer** — most expensive, lowest payoff |

### MVP — first sprint
Ship (a) + (c). Instrument the player for (b) in parallel.

- bge-small-en-v1.5 (no new deps)
- `scikit-learn` for Poisson baseline + EMA decay (~50 MB add, or roll your own — it's `λ_new = α·λ_old + (1-α)·count`)
- `sqlite-vss` once anchor corpus > ~1000 entries (until then, brute-force
  is <50 ms via the existing `topk_cosine` in `tools/search/embed.py`)
- **Do NOT add** sentence-transformers / transformers (brings 800 MB PyTorch)
- **For (b)**: `engagement.db` schema `(call_id, tg, user, event, ts)`
  with `played | skipped | starred`. New `POST /v1/calls/<id>/event`.

The NUC publishes `scanpi/nuc/ranked_feed/<call_id>` with relevance
score. Pi nodes subscribe and offer "NUC says interesting" as a third
sort option alongside chronological + per-TG. Pis don't have to run the
ranker themselves — gracefully degrades when NUC is offline (the
no-SPOF principle holds).

Second model worth keeping warm: `all-MiniLM-L6-v2` for the future
multilingual case. Bge-small is strictly English.

---

## 4. Tailnet evolution — don't migrate yet

Current: 3 ScanPi nodes on **pjr488** (shared with dlati, phone).
Heimdall is on **rdcstic55**.

**The threshold for splitting scanpi into its own tailnet is NOT a node
count — it's a trust-boundary event.** The questions, in order:

1. Does a non-Patrick human need their own login? (first time dad gets
   onboarded with personal account, etc.)
2. Does scanpi host data the personal phone shouldn't see?
3. Does Tailscale's free tier (100 devices / 3 users) start to bind?
   — far off, ignore.

**Until then, use ACL tags inside pjr488** (`tag:scanpi`,
`tag:scanpi-admin`, `tag:scanpi-listener`). Don't migrate prematurely.

When it does trigger, the migration path:
1. Stand up new tailnet (`scanpi-mesh`); run scanpi nodes with
   **dual-tailscaled** during transition.
2. Migrate clients tailnet-at-a-time, dlati first, phone last.
3. Sunset pjr488 membership on scanpi nodes after 2 weeks zero connections.

Federating across tailnets (when needed later):
- **Tailscale Funnel + auth in front** is the sanctioned path
  (see `docs/auth.md` per `DEPLOYMENT.md`). Cross-tailnet HTTP, no SSH.
- **Subnet routers** = heavy hammer, defeats separation, avoid.
- **MQTT-only bridge** for selective topic forwarding (e.g. only
  `scanpi/+/alerts/critical/#`) is a clean middle ground.

---

## 5. Sensor-mesh framing — keep ScanPi tight, add companion packages

ScanPi v0.4 has 7 tools, all radio. The `Tool` base is generic (`tools/__init__.py:28-79`)
— `needs_sdr` is just an arbitration knob, not a contract. Adding
non-radio tools is mechanically trivial.

**Sensors that fit cleanly:**

- **RTL_433** (sub-GHz 433/315/868 MHz devices — weather stations, tire
  pressure, garage doors). Dedicated RTL-SDR, `rtl_433 -F json -F mqtt://localhost:1883`,
  `Rtl433Tool` consumes. KB notes the NUC's archived `rtl433_scheduler.py`
  is worth resurrecting. **High value** for neighborhood-awareness framing.
- **ADS-B / 1090** — already integrated weakly via the Dad Pi's pingUSB.
  First-class `AdsbTool` would let multi-node aircraft sightings federate:
  "plane visible at scanpi-1 in Montville at T+0, scanpi at Groton at T+45s"
  → ground-speed/heading sanity-check falls out for free.
- **AIS** (161.975/162.025 MHz). Patrick's Groton location at the Thames
  River mouth → genuinely useful. `AIS-catcher → MQTT → scanpi`, draws on
  the existing geo/Leaflet map alongside ADS-B.
- **Environmental** (BME280 temp/humidity/pressure, MQ-x air quality,
  SDS011 PM2.5). $5-15 modules, GPIO/I2C. **Ship as `scanpi-sensors`
  separate package**, not bundled into core — keeps lite-distro small.
- **Frigate camera bridge** — *not* absorb Frigate (heavyweight,
  Coral/TensorRT). Subscribe to Frigate's MQTT (`frigate/<cam>/person`)
  and federate detections through the same alerts + geo pipelines.
  "Vehicle in driveway" becomes the same event class as
  "GMRS keyed up at 462.7125."

### Architectural answer

**Make the framework generic, not the package.**

- scanpi-v3 stays tightly scoped to radio + federation + UI core
- Add `Tool` subclass conventions for sensor kinds (`needs_sdr=False,
  sensor_kind="env"`) so dashboard knows how to render them
- Ship companion packages that register their tools when installed:
  - `scanpi-sensors` (I2C)
  - `scanpi-rtl433` (sub-GHz devices)
  - `scanpi-frigate-bridge` (camera subscriber)
  - `scanpi-meshtastic` (LoRa)
- mosquitto bus is the integration contract. Everything publishes to
  `scanpi/<host>/<domain>/<event>`; everything reactive subscribes.
  Discovery (mDNS) and dedup (source-tagging) come for free.

Naming: at some point ScanPi-the-radio-scanner becomes the dominant
tool of ScanPi-the-sensor-platform, and you might want to rename the
umbrella (`neighbornet`? `localmesh`?) while keeping the radio tools
branded ScanPi. Wait until you've actually deployed 2-3 non-radio
sensors and grown tired of explaining why "ScanPi" reads temperature.

---

## Prioritized 4-week punch list

| # | Item | Effort | Why |
|---|---|---|---|
| **1** | Cross-node P25 call correlator (`federation/correlator.py`) + multi-site UI badge | ~3 days | Highest payoff — makes existing federation visible to user |
| **2** | Player instrumentation: emit play / skip / star to `engagement.db` | ~1 day | Unblocks ML option (b); the data collection is the long pole |
| **3** | "For you" relevance ranker (ML option a) | ~2 days | NUC-only feature; pis fall back to chronological |
| **4** | Per-TG anomaly burst detector (ML option c) | ~1 day | EMA baseline, alert via existing pipeline |
| **5** | `MeshtasticTool` with meshtasticd + mosquitto path | ~2 days | Blocked on hardware (Heltec ~$30) |
| **6** | `Rtl433Tool` with dedicated RTL-SDR slot | ~2 days | Resurrects archived NUC `rtl433_scheduler.py` work |
| **7** | Document `Tool` extension contract in `docs/extending.md` | ~1 day | The "platform" question's answer expressed in code |

**Total ~12 working days.** Fits in 4 weeks with slack for hardware
delivery + inevitable Pi-USB drama.

### Explicitly deferred
- Speaker diarization / RID tracking — multi-day Pi fight, low marginal value
- Cross-tailnet migration — wait for first non-Patrick named user
- Frigate bridge — wait for a Frigate install in the neighborhood
- LLM-rerank vs news feeds — pay when simple ranker proves insufficient

---

## Loop self-update protocol

This doc is **canonical state**, not history. The /loop running on the
project updates this file at the end of each tick — recording what
shipped, what changed about the fleet, what's next. Future ticks
**re-read this doc first** before deciding what to work on. Pattern:

1. Loop does its substantive work (deploys, merges, code changes, etc).
2. Loop appends/edits the "Latest state" block below with what landed,
   what's deployed where, what changed about the hardware fleet.
3. Loop updates the punch-list if items were completed or new ones
   surfaced.
4. Loop re-arms ScheduleWakeup with a prompt that says "re-read
   docs/architecture-vision.md before choosing this tick's work."

The loop's prompt stays short and stable; this doc carries the
evolving context. That keeps the wakeup prompt from drifting into a
500-line context dump.

---

## Latest state (live — updated by /loop)

**Date:** 2026-05-24

**Fleet:**
- **scanpi** (= scanpi1, Pi 5, krakenrf, 100.99.6.75 / 192.168.4.57, port
  8080) — NESDR SMArTee v5 **+ HackRF One just added** (Bus 001 Device 016).
  HackRF tool loaded with `hackrf_gmrs_frs` profile, currently stopped.
  OP25 active, CC locked, 76 TGs (now 874 after today's expansion). 113k
  search-indexed transcripts. Geo: 438 pins. Alerts: 97 unacked.
- **NUC** (t4-nuc11tnfi7, t4, 100.93.25.6 / 192.168.4.94, port 8090) —
  USRP B200-mini + 2×HackRF + RTL/NESDR/YS1. ScanPi at `/opt/ScanPi`
  (git checkout). Full distro.
- **scanpi-1** (= scanpi2, Pi 4, erika, 100.91.90.37 / 192.168.4.73,
  port 8080) — NESDR + pingUSB. Dad's house in Montville. Lite distro.

All three nodes pulled to master tip today; scanpi2 + scanpi1 use flat
tarball deploys, NUC uses git pull at `/opt/ScanPi`.

**Recent shipped (late evening 2026-05-24 — post-reframe):**
- **`scanpi.local` URL restored** on both pis via `scanpi-mdns-alias.service`
  (systemd unit running `avahi-publish -a -R scanpi.local $(hostname -I)`).
  System hostnames stay `scanpi1` / `scanpi2` for MQTT source-tag
  uniqueness, but the user-facing URL is `http://scanpi.local` on either
  LAN (each LAN is separate, no collision). Persists across reboots
  (`Restart=always`). User explicitly preferred this URL form — earlier
  rename over-rotated.
- **Memory + docs sync**: saved `project_scanpi_vision.md` (sit-awareness
  product reframe), `reference_scanpi_fleet.md` (3-node inventory),
  `feedback_simpleton_ux.md` (beta tester URL rule), `feedback_lan_only_
  security.md` (security constraint), `reference_vision_doc.md` (canon
  pointer). MEMORY.md index refreshed.

**SCOPE REFRAME (user 2026-05-24 late evening, verbatim):**
> "dont make this some dumb shit work hard to make this all a awesome
> system and they utilizes all avaialble sdr to max and will help future
> mesh networks spread for meshtastic and other family sit awareness
> network"

ScanPi is no longer "a radio scanner with extras." It's the **family
situational-awareness mesh** of which radio scanning is one capability.
Future pillars: Meshtastic LoRa, NOAA SAME, APRS, multi-node TDoA
geolocation. Federation MQTT mesh is the substrate every new capability
plugs into. UI should headline the cross-node SitAwareness console, not
hide it behind a sub-tab.

**SDR utilization audit (surveyed 2026-05-24 late evening):**

| Node | SDR | Currently doing | Status |
|---|---|---|---|
| scanpi1 | NESDR SMArTee v5 | OP25 CSWN (Troop E) | ✓ working |
| scanpi1 | **HackRF One** | **NOTHING** | ❌ IDLE |
| scanpi2 | NESDR | OP25 CSWN | ✓ working |
| scanpi2 | pingUSB FTDI | ADS-B → tar1090 | ✓ working |
| NUC | NESDR #1 | OP25 (clmrn_cfg.json) | ✓ working |
| NUC | NESDR #2 | **NOTHING** | ❌ IDLE |
| NUC | **HackRF One** | **NOTHING** | ❌ IDLE |
| NUC | **USRP B200-mini** | **NOTHING** | ❌ IDLE |

Half the fleet's SDRs sit unused. Plan below.

**Federation app-state drift caught in survey:**
- `/api/peers` returns `bridge_enabled: false` on all 3 nodes despite
  mosquitto bridges being configured + running at OS level. ScanPi
  app's internal bridge-status field is decoupled from OS mosquitto.
- `/api/peers` still shows peer hostnames as `scanpi` and `scanpi-1`
  (pre-rename labels). Likely cached from mDNS / Tailscale labels —
  cosmetic but confusing.
- `discovery_running` is true only on scanpi2; false on scanpi1 + NUC.
  Either a discovery loop didn't start on those nodes, or it stopped.

---

**Recent shipped (deeper evening 2026-05-24 — drive-home pass 1):**
- **op25 `socket` import bug FIXED** + deployed to all 3 nodes. Federation
  publish path (close + post-transcribe) was throwing NameError on every
  P25 call, silently dropping the federation event. New PIDs are clean.
- **NUC HackRF lit** — was failing with `RuntimeError: No device found
  with serial number '930c64dc2b8facc3'` (that's scanpi1's HackRF serial,
  baked into NUC's profile). Cleared serial in
  `~/scanpi/profiles/sdrs/hackrf*.toml`, restarted. Now running 19
  channels at 159 MHz: Marine VHF (16/22A/06/09/13/67/68/71/72/DSC-70) +
  NOAA WX1-7 + AIS-A/B. Real situational-awareness coverage.
- **NUC ysone (YS1) confirmed working** — sweeping 902-928 MHz ISM,
  sweep_count climbing. The earlier "No Dongle Found" spam is from a
  background `resetup()` retry path that runs even when the main sweep
  is healthy (bug for later).
- **NUC HackRF profile auto-management gotcha**: ScanPi tool offers
  `POST /tools/hackrf/api/profile/preset` to apply a preset, which
  bakes the device's CURRENT serial into the saved profile. That's why
  the NUC ended up pinned to scanpi1's HackRF serial — someone applied
  a preset from a snapshot/clone of scanpi1. Workaround: edit profile
  TOML directly and set `serial = ""`. Long-term: the preset-save path
  should leave serial blank unless explicitly opted in.
- **Family Mesh dashboard widget shipped** to all 3 nodes (commit
  `bc9677f`). Toggleable from hamburger customize drawer, default-
  hidden so dad's existing layout is unchanged. Shows: self + peer
  status with online/offline dot + last-seen, cross-site call rollup
  ("N calls heard by 2+ nodes in last hour"), and dimmed future-pillar
  slots (Meshtastic, APRS, NOAA SAME, TDoA) so the bigger vision is
  visible without claiming false capabilities.
- **Federation bridge drift cleaned up**:
  - NUC had duplicate bridge configs: app-managed `peer-scanpi.conf` +
    `peer-scanpi-1.conf` (old hostnames, wildcard topics) overwriting
    my source-specific configs. Deleted dups, restored `/etc/mosquitto/
    conf.d/` to root-only perms so app's `federation/bridge.py` can't
    rewrite. (The app's auto-mgmt warns every 10s now in scanpi-v3.log;
    accept that until profile knob `[federation] auto_bridges = false`
    is added.)
  - scanpi1 was MISSING `peer-nuc.conf` entirely (federation half-
    broken in that direction). Added it with source-specific topic
    (`scanpi/t4-NUC11TNFi7/# in 0`).
  - End-to-end mesh verified: `mosquitto_pub` on scanpi2 reached
    subscribers on BOTH scanpi1 AND NUC.

**Recent shipped (2026-05-25 — pass 4, "try what you have"):**
- **RAK4631 (WisBlock) discovered on scanpi1** USB `/dev/ttyACM0` — running
  Meshtastic firmware 2.3.11 (RAK4631 hwModel, role CLIENT). Built
  `meshtastic-bridge.py` (Python service via meshtastic lib + paho-mqtt)
  that reads packets from USB serial and publishes to local mosquitto
  under `msh/<host>/<packet_type>/<node_id>`. Also maintains
  `/run/meshtastic/nodes.json` snapshot. Federation mosquitto bridges
  extended to carry `msh/scanpi1/#` to NUC. Node renamed scanpi1-mesh
  (short: spi1). MQTT config set but RAK has no WiFi — USB bridge IS the
  uplink. Needs GPS module on WisBlock base for position broadcast, OR
  other Meshtastic devices in radio range to populate map.
- **rtl_433 (consumer device decoder) live on NUC NESDR #2** (SN 33882167).
  Service: `rtl-433` apt + `rtl433-aggregator.py` (writes
  `/run/rtl433/devices.json`). Hops 433.92 + 915 MHz. Captures TPMS,
  weather stations, garage doors, smoke alarms, etc. Required killing
  zombie `rtl_test` processes + USB bus soft-reset
  (`echo 0 > /sys/bus/usb/devices/usb3/authorized; echo 1 > …`) after the
  NESDR physically dropped from USB once.
- **Backend `/api/meshtastic`, `/api/federation/meshtastic`,
  `/api/devices`, `/api/federation/devices`** endpoints added
  (commit `6de97dc`, `629706c`). Aggregator pattern same as
  aircraft/ships/peers_geo — fetches each peer's local endpoint and
  merges. Each device record tagged with `via_host` so the map can color
  by source node.
- **Geo map gets two new toggleable layers**: `⌬ Meshtastic` (LoRa nodes
  with positions) and `🌡 Consumer devices (rtl_433)` (cluster pin per
  scanpi receiver showing device count + list popup). LocalStorage
  remembers per-device which layers are on. Both off by default in the
  hidden state.
- **NUC HackRF switched marine_vhf → hackrf_uhf_business** (462-468 MHz,
  23 channels: GMRS + ITIN business). Marine + AIS dropped as primary
  features (user said optional, only useful as Heimdall DOA calibration
  target future). Cleared stale serial in profile (was pinned to
  scanpi1's HackRF, blocked startup).
- **scanpi1 HackRF custom profile `hackrf_se_ct_vhf`** committed
  (`6b10705`). Center 157 MHz, 12 Msps sample rate, **14 channels** in
  one tune covering all SE-CT public safety + paging + Amtrak + NOAA WX:
  GROTON_FIRE (151.295), QVEC_PAGE (152.0075), ELYME_FIRE (154.0625),
  INTCITY_FA (154.265), VFIRE-21/22/23/24 (154.28-.325), STON_FIRE
  (155.775), LM_HOSP_PAGE (158.460), NORWICH_PD (158.850),
  MONTVILLE_FIRE (159.3525), AMTRAK_NEC (160.920),
  NOAA_WX_KHB47 (162.550).
- **Watchlist expanded 12→23 entries** with SE-CT-specific dispatch
  keywords: structure_fire, working_fire, all_hands, mva_injury,
  ems_critical (cardiac arrest, STEMI, stroke alert),
  police_pursuit, weather_severe, town-specific fire calls,
  amtrak_emergency. Pushed to scanpi1 + NUC, both restarted.
- **trunk-recorder source build IN PROGRESS** on NUC (`/home/t4/trunk-recorder`).
  apt deps installed (cmake, gnuradio-dev, gr-osmosdr, boost, fftw, etc.),
  cmake configured, make running. Next session: config CSWN Troop E + K
  control channels, point at USRP, replace narrow OP25 with wideband
  multi-system continuous capture.

**Notable confirmations / corrections:**
- KrakenSDR is **NOT on scanpi1** — user tried it there, moved to a
  separate machine called "thor" (not in current tailnet). Disabled
  orphan `kraken-watchdog.service` on scanpi1. Heimdall integration
  parked until user joins thor to the tailnet or shares creds.
- scanpi2 (dad's pi) went **offline ~3h before this session**. Tailscale
  status shows `tx>0 rx=0` (uplink lost mid-session). Cannot wake
  remotely. Federation reduced to 2-node (scanpi1 + NUC).
- scanpi1's RTL device is **RTL-SDR.com Blog V4** (SN 00000001), not a
  generic NESDR. Already has bias-tee + HF direct-sample built in — no
  need to buy a v3/v4 separately for HF or Inmarsat use.
- trunk-recorder is **not in apt** — must build from source. ~1hr compile.

**Recent shipped (late evening 2026-05-24 — drive-home pass 2):**
- **Tailscale labels renamed** to match real hostnames: `scanpi`→`scanpi1`,
  `scanpi-1`→`scanpi2`, `t4-nuc11tnfi7`→`nuc`. Via `sudo tailscale set
  --hostname=<name>`. New MagicDNS: `scanpi1.tailee501.ts.net`,
  `scanpi2.tailee501.ts.net`, `nuc.tailee501.ts.net`. Federation
  `[federation] peers` updated on every node + scanpi-v3 restarted to
  re-resolve. `/api/peers` now shows clean names + dashboard_urls.
- **`/api/federation/aircraft` cross-node aggregator endpoint added**
  (commit `0911fae`). NUC fetches `/api/aircraft` from each peer over
  Tailscale + merges. Response: `{nodes: {hostname: {count, aircraft,
  error}, ...}, total_aircraft, node_count}`. Best-effort — slow peer
  becomes empty entry, never 5xxs. Verified live: NUC sees scanpi2's
  UAL688 (United, 22350ft, 41.51N -72.12W) via Tailscale.
- **Family Mesh widget enhanced**: now shows `✈ N` aircraft count per
  peer (from federation aggregator) and clickable `Open →` button to
  jump to that peer's dashboard. NUC's Mesh widget becomes the de-facto
  fleet portal/manager: one place to see all 3 nodes' status, aircraft
  totals, and direct dashboard links.

**Updated drive-home state (post-pass-2):**

✅ scanpi1 HackRF lit — switched profile from `gmrs_frs` (465 MHz UHF, was wrong for the VHF antenna actually attached) to `vhf_public_safety` (153 MHz: Groton Fire / Elyme Fire / Stonington Fire / 4× VFIRE mutual-aid). Antenna-profile match correct now. NUC HackRF stays on `marine_vhf` (UWB antenna handles 159 MHz fine; 6 MHz separation from scanpi1's slice = zero overlap, complementary coverage)
✅ NUC HackRF lit (Marine VHF + NOAA WX + AIS, 19ch)
✅ NUC ysone (YS1) lit (902-928 MHz ISM sweep)
✅ Federation mesh truly working end-to-end
✅ Family Mesh widget shipped to all 3
✅ Mesh widget shows peer aircraft count + clickable dashboard links
✅ Cross-node ADS-B aggregation live (NUC sees dad's UAL688)
✅ scanpi.local URL restored
✅ socket bug fixed everywhere
✅ Tailscale labels clean (scanpi1, scanpi2, nuc)
~~🟡 NUC USRP B200-mini — still idle~~ → CORRECTED: USRP B200-mini was
   actually OP25's SDR all along (clmrn_cfg.json: `"args": "uhd,serial=
   31FD9D0"`). Earlier survey was wrong — `lsusb` showed it on bus
   003/018 with no claimant in `lsof`, but multi_rx.py opens it via UHD
   library. Active. Not idle.
✅ NUC NESDR #1 (SN 00000001) lit — dump1090-fa systemd service
   `dump1090.service` reads it, writes /run/readsb/aircraft.json, feeds
   /api/aircraft and the federation aggregator. Required killing stuck
   `rtl_test` processes from earlier health-check loops that wedged
   `usb_claim_interface error -6`. ScanPi-v3 health monitor should
   gracefully handle device-busy without leaving zombies — file as bug.
✅ NUC NESDR #2 (SN 33882167) — GMRS tool's reserved SDR (per env var
   SCANPI_GMRS_SDR=numchan=1 rtl=33882167). GMRS tool currently
   "stopped" — could activate to use it. Or repurpose for another P25
   system. Either way, no longer "unknown idle."
✅ ADS-B aircraft as PINS on Geo Map (commit `7637a7e`) — geo page
   subscribes to /api/federation/aircraft every 6s, renders cross-node
   aircraft as rotated triangle markers color-coded by source node
   (cyan/orange/violet/green). Click for callsign + altitude + speed +
   heading + "via <peer>" attribution. Tested: NUC sees its 5 +
   scanpi2's 1; all visible as pins on all 3 nodes' maps.
🟡 ysone RFCAT spam on scanpi1+scanpi2 (no hardware there — needs gating)
🟡 NUC federation bridge auto-mgmt warns 10s (needs profile knob)
🟡 mosquitto reload from app fails (needs polkit/sudoers rule for app user)
🟡 dad's phone end-to-end QC — not done; he needs to confirm he can hit `http://scanpi.local`

## NEXT SESSION: drive home (in priority order)

**1. Light up scanpi1's HackRF (highest leverage, smallest scope).**
   The HackRF tool is loaded with `hackrf_gmrs_frs` profile but "currently
   stopped" per earlier state. Start it. Concretely:
   - POST `/api/coordinator/activate {"tool_id":"hackrf"}` while OP25 is
     also active? Check whether the coordinator allows multi-tool active
     state. If not, the design needs to support concurrent tools on
     different SDRs.
   - Verify HackRF starts cleanly without claiming the NESDR or
     interfering with OP25.
   - Default it to: GMRS/FRS continuous scan + 162.4xx NOAA WX rotation +
     opportunistic 25-30 MHz wideband survey when not scanning.
   - Publish hackrf events to `scanpi/scanpi1/hackrf/...` topic so
     federation carries them.

**2. Build the SitAwareness Mesh console widget.**
   This is the user-asked "bigger picture" view. Built as a customize
   drawer widget so dad can toggle it on. Specs:
   - `data-widget="mesh-overview"`, default-hidden (dad can opt in).
   - Panel content (3 rows):
     - Peer status grid: each node card shows online/offline, current
       active tool(s), SDR utilization (HackRF/USRP/NESDR badges with
       what each is doing), last-seen latency.
     - Cross-site event feed: last N federation events (P25 calls
       correlated across nodes, peer ADS-B contacts, future Meshtastic
       msgs). Click → details.
     - "Plug-in slots" preview: dim entries for Meshtastic, APRS,
       NOAA SAME marked "future" so dad sees the bigger vision.
   - Data source: `/api/federation/peers` + `/api/federation/canonical_
     calls?since_s=900` (already exist) + new endpoint `/api/federation/
     mesh_status` aggregating SDR utilization per peer.

**3. NUC USRP + HackRF + second NESDR utilization.**
   The NUC has the best instrument in the fleet (USRP B200-mini, 70 MHz
   - 6 GHz, 56 MHz BW) sitting idle. Options to pick from:
   - USRP: continuous NOAA WX + weather radio + HF/SW receive on a
     fixed band. Or: second P25 system (different state/region) for
     comparative coverage.
   - NUC HackRF: anomaly-detection wideband survey (already designed
     in `BurstDetector`, just needs to be wired with HackRF as source).
   - NUC NESDR #2: VHF aviation (118-137 AM) or marine (156-162 FM) or
     a third P25 system.
   Pick one per SDR and wire it. Don't over-design.

**4. Meshtastic plug-in architecture (no hardware yet — design only).**
   Reserve `scanpi/<host>/meshtastic/{rx,tx,nodes,position}` topic
   namespace. Add a stub `tools/meshtastic/` module that's no-op without
   hardware but registers as a federation publisher when present. Update
   `profiles/sdrs/meshtastic.toml` per docs/architecture-vision.md
   section 1 above. User gets the cheap Heltec WiFi LoRa 32 v3 (~$30)
   when ready to actually wire it.

**5. Fix federation app-state drift.**
   - `bridge_enabled` should reflect actual mosquitto bridge state —
     poll `/etc/mosquitto/conf.d/peer-*.conf` count or `mosquitto_ctrl`.
   - `discovery_running` false on scanpi1+NUC — restart discovery loop
     or fix race in `app_v3.py` startup.
   - Refresh peer hostname display from current node `/api/health` host
     field rather than mDNS cache.

**6. Real end-to-end QC (the "drive home" finale).**
   - Confirm dad can hit `http://scanpi.local` from his phone on his
     LAN. (Direct confirmation, not assumption.)
   - Confirm sister beta-test plan: pick a date, draft a 3-line
     "what to look at" note for them.
   - Trigger a real P25 call (wait or use a Troop E radio if available),
     verify it shows up correlated on at least 2 nodes' dashboards with
     the multi-site badge.

**Hostname renames executed (cleanup detail from earlier today):** scanpi → `scanpi1`, scanpi-1 → `scanpi2`
  via `hostnamectl set-hostname` + `/etc/hosts` update + scanpi-v3
  restart so `mqtt_topics.topic()` picks up the new gethostname.
  Tailscale labels unchanged. New mDNS names: `scanpi1.local` /
  `scanpi2.local` PLUS `scanpi.local` (avahi alias service, see above).
- **Mosquitto bridge configs rewritten with source-specific topics**:
  each bridge now subscribes only to its peer's hostname-tagged topic
  (`topic scanpi/<peer_hostname>/# in 0` + `try_private true`). Cross-
  broker delivery verified end-to-end. Loop-safe — no bridge pulls in
  its own publishes via a chain.
- **Port-80 access on all 3 nodes** so casual users (dad's phone,
  family tablet) don't need `:8080` in URLs:
  - scanpi2: lighttpd reverse-proxies `/` to scanpi-v3:8080, keeping
    /tar1090/ aliased on the same port (mod_proxy enabled via
    `99-scanpi-dashboard.conf`)
  - scanpi1: iptables NAT redirect 80→8080, persisted via systemd
    oneshot `scanpi-port80-redirect.service`
  - NUC: iptables NAT redirect 80→8090 (note the NUC port differs),
    same systemd oneshot pattern
  Casual URLs now: `http://192.168.4.57` (scanpi1), `192.168.4.73`
  (scanpi2), `192.168.4.94` (NUC). All just-the-IP works.
- **Multi-site federation badge live on dashboard**: when correlator
  matches a local call to peer captures, row shows `📡 +N` badge in
  green-glow border, and player loads `canonical.best_audio_url` (peer
  with max SNR) instead of local capture.

**Recent shipped (later 2026-05-24):**
- **Manual peer seed in federation/discovery.py** — `[federation] peers
  = ["host:port", ...]` in profile.toml lets nodes find each other
  across LANs over Tailscale (mDNS is link-local). Re-resolves on
  every prune cycle so peers never expire when manual-seeded.
- **3-node federation mesh wired live**: scanpi ↔ NUC ↔ scanpi-1, all
  visible in `/api/peers` on each node, all running the correlator.
  Each node's profile.toml seeded with the other two as
  Tailscale MagicDNS names.
- **Mosquitto bridges ACTIVE across all 3 nodes** — each broker now
  binds `0.0.0.0:1883` and has `/etc/mosquitto/conf.d/peer-<host>.conf`
  for each peer (subscribe inbound, `topic scanpi/+/# in 0`). End-to-end
  MQTT flow verified: publish on scanpi reaches NUC subscriber. The
  cross-node correlator now ACTUALLY sees peer events (vs the prior
  state where each correlator only saw its own broker). Configs are
  pre-wired manually + persisted on disk so survive reboots.
  Note: `/api/peers` still reports `bridge_enabled: false` — that's
  the runtime auto-bridge module (federation/bridge.py) which can't
  write /etc/mosquitto/conf.d/ as a non-root user. The pre-wired
  configs are the operational source of truth. Worth fixing the
  reporting to reflect "bridges_present" by reading the conf.d dir.
- **Tier 1 dashboard customize**: per-widget checkboxes + ↑↓ reorder
  in hamburger drawer, layout persisted to localStorage.

**Recent shipped (2026-05-24):**
- Federation Tier 1 scaffolding (mDNS discovery, mosquitto bridge
  auto-config, source-tagged MQTT topics)
- Dashboard rewrite: scanner-style main panel, hamburger drawer for tools,
  persistent player, three-way playback modes (LATEST/SMART/CATCH-UP),
  Hold-TG / Hold-Town focus filters, color-coded categories by agency,
  conversation grouping, per-TG priority chips
- Audio chain v3: clean `aresample=soxr + 200-3400 Hz bandpass + volume=2.0`
  (no compressor/loudnorm — v2's loudnorm slammed transients on short
  clips, audible as "clip then begin again")
- Smarter OP25 watchdog: time-of-day-aware silence threshold +
  CC-hunting gate (no more 15-min false-trips during evening lulls)
- **Cross-node P25 call correlator** (`federation/correlator.py`) —
  dedupes calls captured by multiple peers via `(NAC,WACN,TGID,RID,
  500ms_window)` key, republishes canonical events. New endpoint
  `GET /api/federation/canonical_calls`.
- **Engagement instrumentation** — players emit play/skip/star events
  to `engagement.db` for future ML ranker
- **Per-TG Poisson anomaly burst detector** — flags TGs whose call rate
  jumps >3σ above EMA baseline; alerts to MQTT + dashboard "Bursts"
  panel
- **`docs/extending.md`** (419 lines) — Tool extension contract for
  companion packages (scanpi-sensors, scanpi-rtl433, etc.)
- 874-entry CSWN talkgroup TSV deployed across all 3 nodes

**Bugs fixed today:**
- `ReferenceError: prevTop is not defined` in renderRecent (merge artifact)
- Dashboard refresh-flicker (intervals bumped 2-4s → 5-30s)
- Audio "clip then begin again" (Variant C chain backoff to .v3)

**Still open (post-v0.4 punch list — see top of this doc):**
- Multi-site UI badge + receiver picker (correlator backend is done;
  dashboard work is the remaining ~1-day task)
- "For you" ML ranker on NUC (item #3) — needs engagement data to
  accumulate (a few days minimum)
- MeshtasticTool (item #5) — blocked on Heltec WiFi LoRa 32 v3 hardware
- Rtl433Tool (item #6)
- Plumb OP25 RSSI/SNR + identify_p25_system NAC/WACN/SYSID through to
  `ActiveCall` so the correlator's `best_audio_url` chooses the
  strongest receive and the canonical key reflects multi-system mesh
- Per-call RID exposed by bridge for future speaker tracking
- Lost-on-merge: 4 deploy patches turned out to be 3-already-in-master
  + 1 (prevTop) already fixed separately. Resolved.
- **Cross-LAN federation wiring** — mDNS discovery is link-local and
  won't find peers across Tailscale (dad's pi in Montville ↔ NUC at
  user's house). Add a manual peer seed knob in profile.toml
  (`[federation] peers = ["t4-nuc11tnfi7:8090"]`) that
  `federation/discovery.py` reads alongside mDNS results, and that
  `federation/bridge.py` writes mosquitto bridge configs against.
  ~1-day implementation. This is what unblocks the dad-pi-sees-
  NUC-enriched-data story end-to-end.
- **NUC-enriched-data UI surfacing on pi dashboards** — once cross-LAN
  federation lands, the pi's dashboard should display NUC-published
  enrichments inline: (a) "✨ enhanced" badge on calls where NUC's
  whisper-small transcript replaces pi's tiny.en hallucination,
  (b) multi-site badge ("also captured by scanpi") with receiver
  picker for the higher-SNR audio, (c) "for you" sort option when
  NUC's relevance scores are flowing. All gracefully degrades when
  NUC is unreachable (pi falls back to local-only). ~2-3 day chunk.
- **Unified geo map with all event kinds** (user 2026-05-24) — currently
  Geo Map only shows transcript-extracted street/town pins. Should also
  render: ADS-B aircraft positions (from `/api/aircraft`), per-call
  pinpoint where the transcript geo-extractor found a location,
  alert hits (red marker for shots-fired/MVA/etc), future meshtastic
  node positions, future RTL_433 fixed-device locations. Pattern:
  every producer publishes `scanpi/<host>/geo/event` with `{lat,lon,
  label,kind,ttl_s,icon_color}`; geo tool subscribes and renders all
  kinds with color-coded markers. Same federation pattern — peer nodes'
  geo events show on every pi's map.

- **Enable mosquitto inter-broker bridges** — federation peers are now
  visible in `/api/peers` and the correlator subscribes locally, but
  each node's broker is still localhost-only so events don't actually
  flow between peers. Need to: (1) rebind each pi's mosquitto from
  `127.0.0.1` to a routable interface (Tailscale interface preferred
  over wlan0/eth0 for cross-LAN reach), (2) wire `federation/bridge.py`
  to write `/etc/mosquitto/conf.d/peer-<host>.conf` from the peer list
  it sees from discovery, (3) reload mosquitto. The `bridge.py` module
  already exists from earlier — needs activation by env flag
  `SCANPI_AUTO_REBIND_MOSQUITTO=1` plus a one-time mosquitto config
  edit. ~half-day to land safely.

- **NUC as transcription upgrader** — pattern for any pi to publish
  `scanpi/<pi>/op25/needs_transcript/<call_id>` (with audio URL); NUC
  subscribes, fetches the audio, runs whisper-small, publishes
  `scanpi/nuc/op25/enhanced_transcript/<call_id>` back. Pi subscribes
  and updates its dashboard row in place. Requires whisper-small
  model loaded on NUC (currently using tiny.en by default).

**Client access shape (user 2026-05-24):** dad's pi at his house is
**headless** — he doesn't have it plugged into a monitor. He'll access
the dashboard from a **phone / tablet / PC on the same home WiFi**.
Implications:
- Mobile-first UX matters. Current dashboard has @media breakpoints at
  900px and 600px (single-column on phone, dimensionless audio play
  controls). **Needs real-device QC** — verify hamburger drawer is
  touch-friendly, persistent player tap targets are big enough,
  recent-calls log is readable, the audio play button doesn't get
  swallowed by the row-click handler on mobile browsers.
- URL discipline: **`http://scanpi.local:8080/`** via mDNS (iOS/macOS/
  modern Android resolve natively; older Android needs the IP
  fallback `http://192.168.4.73:8080/`). "Add to Home Screen" on
  iOS Safari gives an app-like icon that launches fullscreen.
- No Tailscale needed for in-house access. If dad ever wants to check
  from off-network, he'd need Tailscale + scanpi-1 on his phone.
- Same applies to scanpi (Patrick's home pi) — phone/tablet in-house
  access via `http://scanpi.local:8080/` from any device on the home
  WiFi. The NUC is similarly headless and accessed via
  `http://t4-nuc11tnfi7:8090/`.

**Known user-visible bugs:**
- Tailscale SSH re-auth prompts — user needs to update ACL `check` →
  `accept` and save
- "Fix startup process" — user mentioned but didn't specify; could be
  systemd boot ordering, SDR claim race, or dashboard first-paint.
  Needs clarification.
