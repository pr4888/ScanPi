# Fleet audit — 2026-05-25 antenna + profile verification

## Key finding: HackRF profile persistence bug

**Root cause:** `tools/hackrf/__init__.py` uses `find_default_profile()` from
`tools/hackrf/profiles.py` which picks the **alphabetically first** `.toml`
file in `~/scanpi/profiles/sdrs/`. The API endpoint
`POST /tools/hackrf/api/profile/preset?save=true` writes a copy of every
preset switch into the user dir. Once multiple profiles exist there,
`hackrf_gmrs_frs.toml` always wins on next service restart regardless of
what was last active.

**Workaround applied:** pruned each node's user profile dir to keep ONLY
the intended profile per node:

```bash
# scanpi1 — keep SE-CT VHF wide only
sudo rm /home/krakenrf/scanpi/profiles/sdrs/hackrf_{gmrs_frs,marine_vhf,uhf_business,vhf_public_safety}.toml

# NUC — keep UHF business only
sudo rm /home/t4/scanpi/profiles/sdrs/{hackrf0,hackrf_gmrs_frs,hackrf_marine_vhf,hackrf_vhf_public_safety,hackrf_se_ct_vhf}.toml
```

**Real fix needed:** `find_default_profile()` should consult coordinator's
last-active state instead of alphabetical order. Or save the active
profile pointer in `~/scanpi/.scanpi/active_hackrf_profile` and read that.

## Antenna-to-band match audit

| Receiver | Antenna | Tuned band | Match | RSSI floor |
|---|---|---|---|---|
| scanpi1 HackRF | VHF (~160 MHz tuned) | 151-163 MHz SE-CT wide | EXCELLENT | -58 to -63 dB (matches typical VHF antenna response curve, best at 154-159) |
| scanpi1 NESDR (RTL-SDR Blog V4) | unknown whip | 770 MHz P25 | unverified (probable mismatch — needs check) | — |
| scanpi1 RAK4631 | onboard 915 trace | 905-906 MHz Meshtastic | EXCELLENT | bridge stable |
| NUC USRP B200-mini | UWB | 770-825 MHz P25 wideband | acceptable (UWB works; tuned 800 MHz antenna would gain 3-5 dB) | — |
| NUC HackRF | UWB | 454-470 MHz UHF business+GMRS | acceptable (same UWB tradeoff) | -54 to -56 dB |
| NUC YS1 | 915 vertical | 902-928 MHz ISM | EXCELLENT | sweeping continuously |
| NUC NESDR #1 | tuned 1090 patch | 1090 MHz ADS-B | EXCELLENT | aircraft live |
| NUC NESDR #2 (SN 33882167) | unknown | 433+915 rtl_433 | HARDWARE FAIL — drops off USB every few hours | needs cable swap or USB port move |

## Live counts at audit time

- scanpi1 OP25: search index 114,973 transcripts; 98 unacked alerts
- NUC OP25: **4124 calls/24h**, top TG "Groton Town PD" 483 calls,
  6 medical alerts, 1 MVA, 1 emergency
- NUC YS1: 33 sweeps (after restart)
- NUC ADS-B: live tracking aircraft

## Recommendations

1. **Real profile-persistence fix** — replace `find_default_profile()`
   logic with coordinator-tracked last-active pointer. Reduces friction
   when adding new presets.
2. **Replace NUC NESDR #2 USB cable** OR physically move device to a
   different USB port on the NUC. Current cable/port is unstable.
3. **Verify scanpi1 NESDR antenna** — if it's a generic VHF whip, 770 MHz
   P25 reception is mediocre. An 800 MHz J-pole / police vertical would
   meaningfully improve decode rate.
4. **Consider 800 MHz tuned antenna for NUC USRP** — UWB works but a
   dedicated 700-900 MHz antenna would improve wideband P25 capture SNR.

## Files / commits this session

- `profiles/sdrs/presets/hackrf_se_ct_vhf.toml` — 14-channel SE-CT VHF wide profile
- `ops/trunk-recorder/` — config + service + README (live-verified Site 026)
- `/usr/local/bin/meshtastic-bridge.py` (scanpi1) — USB → MQTT bridge
- `/usr/local/bin/rtl433-aggregator.py` (NUC) — JSON parser, devices.json snapshot
- `/api/{meshtastic,devices,location,rf_activity,ships}` + federation aggregators
- Geo map layers: `⌬ Meshtastic`, `🌡 Consumer devices` (commit `629706c`)
- Watchlist expanded 12→23 with SE-CT dispatch keywords
