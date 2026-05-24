# Runbook — renaming the two ScanPi hosts

Goal: rename `scanpi` (Pi 5, original) -> `scanpi1` and `scanpi-1` (Pi 4,
Montville) -> `scanpi2`, both on Tailscale + on the device itself, with
minimal disruption to MQTT, alerts, and the federated dashboard.

Why now: the source-tag topic refactor (`scanpi/<source_host>/...` —
see `src/scanpi/mqtt_topics.py`) bakes `socket.gethostname()` into every
published topic at module-load time. Two hosts named `scanpi` produce
indistinguishable topics; per-host names make every event self-identify.

## 0. Before you start

Plan a five-minute window when neither pi needs to be actively recording
something critical. The system hostname change requires `scanpi-v3` to
restart, which drops in-progress P25 / GMRS audio buffers.

## 1. Tailscale admin rename

Sign in at <https://login.tailscale.com/admin/machines>. For each row,
click the machine name (becomes editable) or use the three-dot menu ->
**Edit machine name**:

| Current   | New      | Tailscale IP    | Notes                  |
|-----------|----------|-----------------|------------------------|
| `scanpi`  | `scanpi1`| 100.99.6.75     | Pi 5, user `krakenrf`  |
| `scanpi-1`| `scanpi2`| 100.91.90.37    | Pi 4, user `erika`     |

Save. MagicDNS propagates in seconds; new names
(`scanpi1.tailee501.ts.net`, `scanpi2.tailee501.ts.net`) resolve
immediately, old names linger briefly.

## 2. System hostname change on each pi

Tailscale SSH (no password — ACL handles auth):

```bash
ssh krakenrf@100.99.6.75 'sudo hostnamectl set-hostname scanpi1 && sudo systemctl restart scanpi-v3'
ssh erika@100.91.90.37   'sudo hostnamectl set-hostname scanpi2 && sudo systemctl restart scanpi-v3'
```

`hostnamectl set-hostname` updates `/etc/hostname` and the running
kernel hostname. The `scanpi-v3` restart is mandatory: the MQTT helper
caches `socket.gethostname()` at import (see `src/scanpi/mqtt_topics.py`
docstring) so a long-running process keeps publishing under the *old*
name until restarted.

If `mosquitto` is also on the pi, restart it too in case its logs cite
the old hostname:

```bash
ssh krakenrf@100.99.6.75 'sudo systemctl restart mosquitto'
ssh erika@100.91.90.37   'sudo systemctl restart mosquitto'
```

## 3. Order of operations (minimize MQTT confusion)

1. **Tailscale admin first** (step 1). DNS-only — no process impact.
2. **Pi 5: `scanpi` -> `scanpi1`** (step 2 first SSH). `scanpi-v3`
   restart cuts over MQTT topics cleanly from the old name.
3. **Pi 4: `scanpi-1` -> `scanpi2`** (step 2 second SSH). Sequential,
   not parallel, so the federated dashboard never sees two anonymous
   `scanpi/scanpi/...` feeds at the same time.
4. **Backwards-compat shim covers the gap.**
   `SCANPI_MQTT_LEGACY_TOPICS=1` (default on) keeps external
   subscribers still bound to bare `scanpi/alerts/...` working through
   both renames. Migrate them to `scanpi/+/alerts/...` on their own
   schedule, then remove the shim per `src/scanpi/mqtt_topics.py`.

## 4. Repo references that may need updating

After the rename, sweep the repo. Most hits don't need editing because
the names in docs are already forward-looking or mDNS-driven:

| Search                         | Where today                          | Action |
|---|---|---|
| `grep -rn "scanpi-1" .`        | no matches                           | confirm |
| `grep -rn "scanpi\.tailee501"` | no matches                           | confirm |
| `tailee501`                    | `docs/federation.md`                 | tailnet name, leave |
| `scanpi1`                      | `docs/federation.md` (now real)      | prose stays accurate |
| `192.168.4.57`                 | `AGENT_CONTRACT.md`                  | historical, leave |
| `scanpi.local`                 | `README.md`, `docs/imaging.md`, `install/install.sh`, `src/scanpi/tools/hackrf/README.md` | mDNS auto-tracks hostname; optionally tighten URLs to `scanpi1.local` / `scanpi2.local` |

## 5. Verification

From your laptop (must be on the tailnet):

```bash
tailscale status | grep -E 'scanpi[12]'        # one line each, new names
ssh krakenrf@scanpi1 hostname                  # -> scanpi1
ssh erika@scanpi2   hostname                   # -> scanpi2
ssh krakenrf@scanpi1 'systemctl is-active scanpi-v3'   # -> active
ssh erika@scanpi2   'systemctl is-active scanpi-v3'   # -> active
```

Hit the dashboards at their new URLs:

```
http://scanpi1:8080/                          # LAN
http://scanpi2:8080/
http://scanpi1.tailee501.ts.net:8080/         # MagicDNS
http://scanpi2.tailee501.ts.net:8080/
```

MQTT smoke-check (run on either pi):

```bash
ssh krakenrf@scanpi1 'mosquitto_sub -h localhost -t "scanpi/+/alerts/#" -v -C 5'
```

Every line should start with `scanpi/scanpi1/...` or
`scanpi/scanpi2/...`, never bare `scanpi/...` (the legacy mirror fires
as a second copy of each event while the shim is on).

## 6. Rollback

Reverse step 2 (`hostnamectl set-hostname scanpi` + restart `scanpi-v3`)
on each pi, then edit the Tailscale admin names back. External
subscribers stay functional regardless thanks to the legacy-topic shim.
