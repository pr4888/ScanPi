"""ScanPi federation — multi-pi peer discovery + mosquitto bridge auto-config.

Per `docs/federation.md`, every ScanPi must remain fully functional standalone.
Federation is *progressive enhancement*: discovery and bridging modules are
designed so that any failure (zeroconf can't bind, /etc/mosquitto isn't
writable, network is down) is logged and the rest of scanpi-v3 keeps running.

Modules:
  - discovery:  mDNS / zeroconf advertise + browse for `_scanpi._tcp.local.`
  - bridge:     watches discovered peers and writes mosquitto bridge configs
  - correlator: cross-node P25 call deduper (architecture-vision.md item #1)
"""
from __future__ import annotations

from . import bridge, correlator, discovery
from .correlator import Correlator
from .discovery import AppMeta, PeerInfo

__all__ = ["AppMeta", "PeerInfo", "Correlator", "bridge",
           "correlator", "discovery"]
