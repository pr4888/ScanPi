# L-band SDR rotator

Generic time-slicing framework for an RTL-SDR across multiple decoders.

## Why

One RTL-SDR can only tune to ONE center frequency at a time, sampling
~2.4 MHz of bandwidth. Multiple L-band signals of interest (Inmarsat
AERO, STD-C, Iridium, GPS, etc.) are scattered across 1.0-2.1 GHz —
much wider than a single tune. Solution: time-share.

The rotator:
- Reads a YAML config defining slots (each = freq + decoder + duration)
- Cycles through them sequentially
- Kills any running decoder cleanly before starting the next
- Publishes current-slot status to MQTT for federation visibility

## Flexible for end users

Edit `/etc/scanpi/lband-rotation.yaml` — add your own slots without
touching code. Each slot is just `{name, center_hz, sample_rate,
duration_min, cmd}`. Any command that takes RTL-SDR samples works.

Example adds:
```yaml
- name: "my-custom-433"
  center_hz: 433920000
  sample_rate: 1024000
  duration_min: 30
  cmd: "rtl_433 -d 1 -f 433.92M -F json:/var/log/lband/rtl433.json"
```

## Installed decoders (as of 2026-05-26)

| Decoder | Path | What it does |
|---|---|---|
| **iridium-extractor** (gr-iridium) | `/usr/bin/iridium-extractor` | Decodes Iridium short bursts at 1626 MHz |
| rtl_sdr | `/usr/bin/rtl_sdr` | Raw IQ capture (for offline JAERO/Scytale-C processing) |
| rtl_power | `/usr/bin/rtl_power` | Spectrum sweep CSV (good for GPS baseline) |

## Decoders to install (next session)

- **JAERO** — Inmarsat AERO ACARS decoder. GUI Qt app, has headless mode.
  Source: github.com/jontio/JAERO. Build from source.
- **Scytale-C** — Inmarsat STD-C maritime decoder.
  Source: github.com/Scytale-C/Scytale-C-Service.
- **acarsdec** — Modern multi-protocol ACARS decoder.
- **gqrx-record** — Record specific bandwidth for offline review.

Each just becomes a new `cmd:` entry in the YAML.

## How to install (on NUC)

```bash
sudo cp /opt/ScanPi/ops/lband-rotator/rotator.py /usr/local/bin/lband-rotator.py
sudo chmod +x /usr/local/bin/lband-rotator.py
sudo mkdir -p /etc/scanpi /var/log/lband
sudo cp /opt/ScanPi/ops/lband-rotator/lband-rotation.yaml /etc/scanpi/
sudo cp /opt/ScanPi/ops/lband-rotator/lband-rotator.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lband-rotator
```

## How to monitor

```bash
# Current slot via MQTT (fleet visibility)
mosquitto_sub -h localhost -t "scanpi/+/lband/status" -v

# Live log
tail -f /var/log/lband/rotator.log

# Per-decoder logs
tail -f /var/log/lband/iridium.log
tail -f /var/log/lband/inmarsat-aero.log
```

## How to consume the data (offline)

| File | Tool |
|---|---|
| `/var/log/lband/iridium-decoded.bits` | `iridium-parser.py` from gr-iridium |
| `/var/log/lband/aero-iq.bin` | JAERO offline mode (when installed) |
| `/var/log/lband/stdc-iq.bin` | Scytale-C (when installed) |
| `/var/log/lband/gps-spectrum.csv` | `heatmap.py` (rtl-sdr tools) |

## Federation MQTT topic

```
scanpi/<hostname>/lband/status   — current slot info + timestamp
```

Other nodes can subscribe + show on dashboard which band/decoder is
currently active on the L-band SDR.
