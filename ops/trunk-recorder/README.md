# trunk-recorder for NUC USRP B200-mini

Wideband P25 multi-system capture for CSWN Troop E.

## What this is

trunk-recorder 5.2.0 (built from source on NUC, `/home/t4/trunk-recorder/`)
configured to decode the CSWN P25 Phase II system via the USRP B200-mini.
Replaces OP25's single-call-at-a-time decode with continuous wideband
capture of ALL voice channels on the system.

## Why it's disabled by default

OP25 (in scanpi-v3) and trunk-recorder both want the USRP. They CONFLICT —
only one can hold the USB device at a time. We default to OP25 because it
has full dashboard integration (calls visible, federation correlator,
multi-site badge, etc.). trunk-recorder is the opt-in alternative for when
you want archival quality + see EVERY call instead of one at a time.

## How to switch from OP25 → trunk-recorder

```
sudo systemctl stop scanpi-v3        # releases USRP from OP25
sudo systemctl start trunk-recorder  # claims USRP
```

trunk-recorder writes captured audio to `/home/t4/trunk-recorder/audio/`
and call metadata as JSON next to each WAV.

## How to switch back

```
sudo systemctl stop trunk-recorder
sudo systemctl start scanpi-v3
```

## Live verified

Decoded successfully on first attempt:
- WACN: BEE00 (CSWN)
- NAC: 3A6 (Troop E)
- Site ID: 026 (RFSS 001)
- Control channels active: 773.131250, 773.931250 MHz

## Integration TODO (next session)

- Watch trunk-recorder's call log JSON → publish to MQTT in scanpi
  ActiveCall format → federation correlator picks up cross-node
- Then trunk-recorder calls appear in the dashboard like OP25 calls
- Once integrated, trunk-recorder can replace OP25 on NUC permanently
