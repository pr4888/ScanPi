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
