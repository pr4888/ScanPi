# Handoff to workstation 248 — pickup where this session ended

Last session date: 2026-05-25. Workstation about to sleep/shut off — this
doc captures complete state so workstation 248 can resume seamlessly.

## What's running RIGHT NOW (no action needed to maintain)

All scanpi nodes are autonomous services. **The pi/NUC fleet keeps running regardless of which workstation you SSH from.** Nothing dies when this workstation sleeps.

| Node | Address | Services up |
|---|---|---|
| scanpi1 (Groton home) | krakenrf@100.99.6.75 (Tailscale) / 192.168.4.57 LAN / `scanpi.local` | scanpi-v3 on :8080, OP25 (watchdog), HackRF VHF, alerts, search (114k), geo (441 pins). RAK4631 Meshtastic bridge running. |
| NUC (Groton home) | t4@100.93.25.6 (Tailscale) / 192.168.4.94 LAN | scanpi-v3 on :8090, OP25 (4012 calls/24h), HackRF UHF (462-468), YS1 (54k+ sweeps), dump1090 ADS-B (48 msg/sec, 15-23 aircraft). trunk-recorder installed but DISABLED. rtl_433 service has race bug. |
| scanpi2 (Montville, dad's) | erika@100.91.90.37 (Tailscale) / 192.168.4.73 LAN / `scanpi.local` (his side) | **✅ BACK ONLINE** (uptime 4h 20min as of 21:58 EDT — rebooted ~17:38). All 7 tools loaded, OP25 active, federation 3-node restored. |

## Fleet dashboard URLs (open in browser from workstation 248)

- `http://scanpi.local` — defaults to scanpi1 on home LAN
- `http://nuc.tailee501.ts.net:8090/` — NUC dashboard (Tailscale)
- `http://100.99.6.75:8080/` — scanpi1 via Tailscale IP
- `http://100.93.25.6:8090/` — NUC via Tailscale IP
- `http://scanpi2.tailee501.ts.net:8080/` — dad's pi (when back online)

## Late-night session 2026-05-26 (post-workstation-handoff)

After the workstation handoff, more work landed:

- **scanpi1 OP25 fixed** — root cause was the OP25 config (`clmrn_cfg_sdr1.json`) hard-coded the old NESDR's serial `26480630`, but the Blog V4 that's now plugged in is SN `00000001`. Updated to `rtl=0` (index-based). Now decoding CSWN.
- **NUC NESDR #2 antenna identified** — user clarified it's a "rattlesnake stubby" antenna for **1100+ MHz L-band**, NOT UHF 700-900. Rtl_433 at 433/915 MHz was wrong band entirely.
- **gr-iridium built from source** on NUC (`/usr/bin/iridium-extractor` ready). Took ~10 min. Iridium decoder now available.
- **L-band rotator framework shipped** (`ops/lband-rotator/`):
  - Generic YAML-config rotation orchestrator (`rotator.py`)
  - Time-slices NESDR #2 across multiple L-band decoders
  - Default cycle: Inmarsat AERO (4h IQ capture) → STDC (4h IQ capture) → Iridium (4h real decode) → GPS spectrum baseline (1h) → repeat
  - End-user extensible: edit `/etc/scanpi/lband-rotation.yaml` to add own slots, no code changes
  - MQTT status publish to `scanpi/nuc/lband/status` for fleet visibility
  - Restart-resilient: if a decoder dies, idles rest of slot rather than rapid-cycling
- **rtl_sdr USB stability**: lowered sample rate 2.4M → 1.024M to avoid Library error -5 on NUC NESDR #2. Capture stable.
- **rtl_433 (433 MHz) disabled** since antenna is wrong band. Re-enable if user adds proper 433/915 antenna.

**E4000 tuner upper range confirmed via rtl_sdr sweep:**
- 1090 MHz ✅
- 1200 MHz ❌ (E4000 chip gap, narrow)
- 1300-2100 MHz ✅ (continuous, covers AERO/GPS/Iridium cleanly)
- 2200 MHz ❌ (top edge)

## In-progress work / open issues

### High-priority (next session start here)

1. **scanpi1 USB splitter is power-only (no data lines)** — ESP32s + RAK4631 Meshtastic plugged in but DON'T enumerate. Symptom: `lsusb` on scanpi1 shows only HackRF, no `/dev/ttyACM*`. Fix: swap for a real powered USB **data** hub ($10 Anker/Sabrent USB 3.0). Until then, ESP32 + Meshtastic work is blocked.

2. **scanpi1 HackRF VHF antenna underperforms** — NOAA WX KHB47 (Montville line-of-sight) reads only -62 dB. Antenna falls off above 158 MHz. Either upgrade antenna OR shift HackRF center freq to 155 MHz to match antenna sweet spot.

3. **rtl_433 service race condition on NUC** — Manual `rtl_433 -d 1 -f 915M` works fine (tunes Elonics E4000 at 915 MHz). Service starts then immediately exits. Suspect bash pipe pattern (stderr 2>&1 mixed into stdin of aggregator). Fix: decouple via UDP output mode — rtl_433 writes JSON to UDP, separate aggregator service listens.

4. **scanpi2 (dad's pi) power-cycle** — User needs to ping dad to power-cycle. No remote action possible.

### Mid-priority

5. **scanpi1 squelch API bug** — `/tools/hackrf/api/channels` reports squelch_db=-25 even when profile file has -45. Investigate hackrf channelizer code path; profile per-channel squelch may not propagate to API render or to actual squelch threshold.

6. **trunk-recorder → scanpi MQTT integration** — trunk-recorder v5.2.0 built + verified live-decoding CSWN Site 026 NAC 3A6 WACN BEE00. Service installed but disabled (would conflict with OP25 on USRP). Bridge needed: parse trunk-recorder's call_log JSON → publish to MQTT in scanpi ActiveCall format → federation correlator picks up.

7. **Meshtastic channel — join existing mesh** — RAK4631 is on default LongFast. User has existing Meshtastic devices on their own channel. Need URL from user's other device, then: `meshtastic --port /dev/ttyACM0 --seturl <URL>`.

### Low-priority

8. NUC NESDR #2 (SN 33882167) USB drops periodically — hardware-layer issue. Soft USB reset via `echo 0 > /sys/bus/usb/devices/usb3/authorized; echo 1 > …` works. Long-term: replace USB cable or move to different port.

9. KrakenSDR is on a separate machine called "thor" not in current tailnet. Heimdall DOA work parked until user joins thor.

## Latest commits this session

```
0ab3233 audio: v4 dynaudnorm + volume 2.5
983ad4c dashboard: Recent Calls merges peer-only canonical calls (via nuc tag)
9d20a89 dashboard: peer-links section at top of hamburger drawer
626e074 docs/vision: pass 4
6b10705 hackrf: SE-CT wide VHF preset (14 channels in one tune)
629706c rtl_433 map layer + NUC HackRF UHF
6de97dc Meshtastic API + map layer
98ee670 ops/trunk-recorder (config + service + README)
177e8e1 dump1090 NUC NESDR + geo aircraft pins
0911fae /api/federation/aircraft + Mesh peer links
```

All pushed to `master` on github.com/pr4888/ScanPi.

## To resume from workstation 248

```bash
# 1. Pull latest
cd <your-scanpi-repo-clone> && git pull origin master

# 2. Or fresh clone
git clone https://github.com/pr4888/ScanPi.git
cd ScanPi

# 3. Confirm Tailscale up
tailscale status | grep -E "scanpi|nuc"
# scanpi1 + nuc should show active. scanpi2 likely still offline.

# 4. Quick health check
curl -sf http://scanpi.local/api/health
curl -sf http://nuc.tailee501.ts.net:8090/api/health
curl -sf http://scanpi.local/api/federation/canonical_calls?since_s=300

# 5. Open dashboard
# http://scanpi.local — primary
# Hamburger → peer-links section → click NUC to jump

# 6. Latest vision doc state
less docs/architecture-vision.md   # "Latest state" block at bottom
less docs/fleet-audit-2026-05-25.md # antenna audit
less docs/HANDOFF-from-workstation-248.md  # this doc
```

## Open agent to resume Claude Code from workstation 248

Tell Claude on workstation 248:

> Resume from `docs/HANDOFF-from-workstation-248.md`. Priorities in
> order: (1) verify all 3 nodes via /api/health; (2) check if dad's
> scanpi2 came back; (3) try to fix rtl_433 service race condition;
> (4) write trunk-recorder → MQTT bridge integration; (5) audit Meshtastic
> + ESP32 status (likely still blocked by power-only USB splitter).

## SSH cheat sheet

```bash
# scanpi1 (Groton home pi — has HackRF + Meshtastic RAK4631)
ssh krakenrf@100.99.6.75
# alternate: ssh krakenrf@scanpi.local (LAN), ssh krakenrf@scanpi1.tailee501.ts.net

# NUC (Groton — federation hub, OP25, ADS-B, rtl_433, YS1)
ssh t4@100.93.25.6
# alternate: ssh t4@nuc.tailee501.ts.net

# scanpi2 (Montville — dad's pi, currently offline)
ssh erika@100.91.90.37
# alternate: ssh erika@scanpi2.tailee501.ts.net, ssh erika@192.168.4.73 (his LAN)
```

## Key file locations on the nodes

| Node | Path | Purpose |
|---|---|---|
| scanpi1 | `/home/krakenrf/ScanPi/` | scanpi-v3 source (deployed via scp+restart) |
| scanpi1 | `/home/krakenrf/scanpi/profiles/sdrs/hackrf_se_ct_vhf.toml` | active HackRF profile |
| scanpi1 | `/usr/local/bin/meshtastic-bridge.py` | RAK4631 USB → MQTT bridge |
| scanpi1 | `/run/meshtastic/nodes.json` | Meshtastic nodes snapshot |
| NUC | `/opt/ScanPi/` | scanpi-v3 source (deployed via git pull) |
| NUC | `/usr/local/bin/rtl_433`, `/usr/local/bin/rtl433-aggregator.py` | rtl_433 + aggregator |
| NUC | `/etc/systemd/system/rtl433.service` | rtl_433 service (race-buggy, see above) |
| NUC | `/home/t4/trunk-recorder/` | trunk-recorder binary + config |
| NUC | `/etc/systemd/system/trunk-recorder.service` | trunk-recorder service (DISABLED on purpose) |
| All | `/etc/mosquitto/conf.d/peer-*.conf` | federation MQTT bridge configs |
