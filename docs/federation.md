# Federation — multi-ScanPi architecture

> Design doc, not yet implemented. Last updated 2026-05-23.

## Constraint

**Each ScanPi must work fully standalone on its local network, with no
dependency on peers, a manager node, or the internet.** Federation is a
*progressive enhancement* — every connection that becomes available adds
capability, but losing any connection must degrade gracefully back to
standalone operation. There is no single point of failure; there is no
"central server" that ScanPis must reach.

This is the foundational architectural principle for everything below.

## Tiers

### Tier 0 — Standalone

What every ScanPi does today, alone on its local network with no internet:

- `scanpi-v3` dashboard on `:8080` (FastAPI + the existing tool framework).
- All tools that don't need external services: `op25`, `gmrs`, `ysone`,
  `search`, `alerts`, `hackrf`, plus optional pingUSB → tar1090 ADS-B map.
- Local SQLite per-pi.
- Local `mosquitto` broker on `:1883` for inter-tool events.
- Local whisper (tiny) transcription.
- Pre-cached map tiles, locally-stored talkgroup TSVs, locally-stored
  watchlist YAML.
- Audio recordings stored on local disk with the existing retention policy.

A ScanPi yanked off the LAN entirely must keep recording, transcribing,
serving its UI, and firing alerts. This is the baseline.

### Tier 1 — LAN peers (still no internet required)

When ScanPis (or a NUC running the same software in "manager mode") can
reach each other on the LAN, they federate automatically:

- **Peer discovery via mDNS / avahi.** Each instance advertises an
  `_scanpi._tcp` service with `host`, `port` (8080), `tools=[...]`,
  `role=pi|manager`, `version`. Each instance subscribes to the same
  service type and learns peers without configuration.
- **Mosquitto bridge auto-configures** when a peer is discovered. Bridge
  is one-way per direction (publish-only outbound, subscribe-only inbound)
  so loops are impossible. Topics are source-tagged
  (`scanpi/<source_host>/op25/call`, etc.), so a federated event always
  carries provenance.
- **Federated dashboard with cross-peer links.** The UI lists all known
  peers with live activity summaries. Every peer entry is a clickable
  link to that peer's dashboard URL (the URL the peer advertised in its
  mDNS TXT record — typically `http://<peer-host>:8080/` on LAN or
  `http://<peer-host>.tailee501.ts.net:8080/` on Tailscale). Per-tool
  links go to the specific tool on the peer (e.g., "Troop E on scanpi1"
  → `http://scanpi1:8080/tools/op25/`). The browser talks directly to
  the peer's `:8080` — no proxying — so the link works whether the
  current pi is reachable or not, as long as the user's browser can
  reach the peer. This is critical: a federated UI that depends on the
  current pi to render the remote dashboard would violate the no-SPOF
  rule.
- **Transcription offload.** If any peer advertises `transcribe=whisper-medium`
  (typical for NUC, never for Pi), audio file refs from P25/GMRS calls
  are published with `wants_transcription=true`; the highest-capacity peer
  pulls audio, transcribes, publishes the result back under the original
  call ID. Falls back to local tiny model if no peer offers it.
- **Cross-pi correlation.** When two peers report a call on the same NAC
  + TGID within a small time window, the federated UI flags it as
  multi-site coverage (useful for simulcast detection / coverage maps).
- **Graceful degradation.** Losing all peers = back to Tier 0. No errors,
  just a quieter dashboard.

The NUC's only special status at this tier is that it's a fat peer:
more disk for long-term retention, more CPU for better whisper. If the
NUC is offline, the two Pis still federate with each other directly.

### Tier 2 — Tailscale / internet up

Same mechanisms as Tier 1, just with peers reachable over a wider area
network:

- Tailscale MagicDNS makes remote peers reachable; mDNS-over-Tailscale
  (or a small manual seed list) extends discovery.
- Mosquitto bridges work identically over Tailscale; latency is the only
  difference.
- Internet-only enhancements:
  - Nominatim geocoding for new addresses (vs the cached gazetteer).
  - Talkgroup metadata refresh from RadioReference.
  - On-demand download of larger whisper models.
  - Push notifications to phones over a tailnet-only HTTPS endpoint.
- Each of these is opt-in per ScanPi and degrades to a Tier 0 fallback
  (cached gazetteer / static TSV / tiny model / local-only alerts) when
  the internet is unreachable.

## What this means for code

- New module: `scanpi/federation/discovery.py` — avahi/zeroconf integration.
- New module: `scanpi/federation/bridge.py` — generates mosquitto
  `conf.d/peer-<host>.conf` from discovered peers, reloads broker.
- Topic refactor: every `mosquitto.publish` call gets prefixed with
  `scanpi/<self_host>/`. Subscribers update to match. Backwards-compat
  shim during transition.
- New manager-mode profile: `profiles/manager.toml` — no SDR tools
  enabled, `role=manager` advertised, larger retention windows, bigger
  whisper model.
- Federated dashboard: incremental additions to `app_v3.py` /
  `src/scanpi/web/index.html` to show a peer list and per-peer summary.

## Non-goals

- **No central database.** Each ScanPi owns its own SQLite; the NUC
  (when present) keeps an aggregated copy for analytics, but pis never
  query the NUC to answer their own UI.
- **No proxying.** The federated UI links to peer URLs directly; there
  is no reverse-proxy layer on any ScanPi. Each peer must publish a
  URL the user's browser can reach (LAN IP for local peers, Tailscale
  MagicDNS name for remote). The pi rendering the federated UI does
  not need to be reachable for the peer link to work.
- **No required authentication between peers.** Tailscale ACL handles
  who can reach what; mosquitto is `allow_anonymous true` inside the
  trust zone. Adding TLS/auth is opt-in later, not a launch blocker.
- **No "manager-only" features.** Everything the manager does, a fat
  ScanPi could do. The manager is a configuration, not a separate
  product.
