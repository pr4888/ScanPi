"""ScanPi federation — multi-pi peer discovery (and, later, mosquitto bridge).

Per `docs/federation.md`, every ScanPi must remain fully functional standalone.
Federation is *progressive enhancement*: any module here is designed so that
any failure (zeroconf can't bind, network is down) is logged and the rest of
scanpi-v3 keeps running.

Modules:
  - discovery: mDNS / zeroconf advertise + browse for `_scanpi._tcp.local.`
"""
from __future__ import annotations

from . import discovery
from .discovery import AppMeta, PeerInfo

__all__ = ["AppMeta", "PeerInfo", "discovery"]
