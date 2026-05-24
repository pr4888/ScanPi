"""mDNS peer discovery via python-zeroconf.

Each scanpi-v3 instance advertises an `_scanpi._tcp.local.` service describing
itself (hostname, tools, role, version, dashboard URL). Each instance also
browses the same service type and maintains an in-memory set of peers with
last-seen timestamps. Peers not seen for `PEER_TTL_S` (5 minutes) are pruned.

Robustness contract (see docs/federation.md):
  * Any failure to start zeroconf is logged and swallowed. `start()` returns
    quietly and the rest of scanpi-v3 keeps running. `list_peers()` simply
    returns an empty list when the service is dormant.
  * Internals never raise out of the browser callbacks — exceptions are
    logged and discovery soldiers on.

Public API:
  * dataclass `AppMeta`        — what this instance advertises about itself.
  * dataclass `PeerInfo`       — what a discovered peer looks like.
  * `start(loop, app_meta)`    — begin advertising + browsing.
  * `stop()`                   — tear down.
  * `list_peers()`             — current peer snapshot.
  * `is_running()`             — whether the discovery service is live.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Iterable

log = logging.getLogger(__name__)

SERVICE_TYPE = "_scanpi._tcp.local."
DEFAULT_PORT = 8080
PEER_TTL_S = 300.0   # 5 minutes — drop peers unseen for this long.
_PRUNE_INTERVAL_S = 30.0


# ---------------------------------------------------------------- dataclasses


@dataclass
class AppMeta:
    """What this scanpi-v3 instance advertises about itself.

    `host` should be the short hostname (no .local suffix); zeroconf appends
    the service-type domain itself. `dashboard_url` is the URL a peer should
    open in a browser to reach this instance — critical for cross-peer links
    per the no-proxy rule in docs/federation.md.
    """
    host: str
    port: int = DEFAULT_PORT
    tools: list[str] = field(default_factory=list)
    role: str = "pi"           # "pi" or "manager"
    version: str = ""
    dashboard_url: str = ""    # e.g., http://<host>.local:8080/

    def txt_record(self) -> dict[str, str]:
        """Serialize to the TXT properties that python-zeroconf expects."""
        return {
            "host": self.host,
            "tools": ",".join(self.tools),
            "role": self.role,
            "version": self.version,
            "dashboard_url": self.dashboard_url,
        }


@dataclass
class PeerInfo:
    """One discovered peer. `last_seen` is updated each time we receive an
    advertisement or update for this peer's service."""
    host: str
    ip: str
    port: int = DEFAULT_PORT
    tools: list[str] = field(default_factory=list)
    role: str = "pi"
    version: str = ""
    dashboard_url: str = ""
    last_seen: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "PeerInfo":
        """Round-trip support for tests + future wire formats."""
        return cls(
            host=data["host"],
            ip=data.get("ip", ""),
            port=int(data.get("port", DEFAULT_PORT)),
            tools=list(data.get("tools") or []),
            role=data.get("role", "pi"),
            version=data.get("version", ""),
            dashboard_url=data.get("dashboard_url", ""),
            last_seen=float(data.get("last_seen", time.time())),
        )


# ---------------------------------------------------------------- internal store


class _PeerStore:
    """Thread-safe in-memory peer set keyed by hostname."""

    def __init__(self, ttl_s: float = PEER_TTL_S):
        self._peers: dict[str, PeerInfo] = {}
        self._lock = threading.Lock()
        self._ttl_s = ttl_s

    def upsert(self, peer: PeerInfo) -> None:
        with self._lock:
            self._peers[peer.host] = peer

    def remove(self, host: str) -> None:
        with self._lock:
            self._peers.pop(host, None)

    def list(self) -> list[PeerInfo]:
        with self._lock:
            return list(self._peers.values())

    def prune(self, now: float | None = None) -> list[str]:
        """Drop peers whose `last_seen` is older than the TTL.

        Returns the list of hosts that were pruned (caller can log them)."""
        now = now if now is not None else time.time()
        dropped: list[str] = []
        with self._lock:
            for host, peer in list(self._peers.items()):
                if now - peer.last_seen > self._ttl_s:
                    del self._peers[host]
                    dropped.append(host)
        return dropped

    def clear(self) -> None:
        with self._lock:
            self._peers.clear()


# ---------------------------------------------------------------- module state


_STORE = _PeerStore()
_ZC = None              # zeroconf.Zeroconf instance (None when not running)
_BROWSER = None         # zeroconf.ServiceBrowser
_REGISTERED_INFO = None # zeroconf.ServiceInfo we registered (so we can unregister)
_PRUNE_TASK: asyncio.Task | None = None
_OWN_HOST: str = ""     # hostname of the local instance — filter from peer list
_MANUAL_PEERS: list[str] = []  # configured peer seeds — "host" or "host:port"


# ---------------------------------------------------------------- helpers


def _decode_txt(props) -> dict[str, str]:
    """python-zeroconf returns TXT properties as bytes→bytes (or None for
    bare flags). Normalise to str→str, skipping malformed entries."""
    out: dict[str, str] = {}
    if not props:
        return out
    for k, v in props.items():
        try:
            ks = k.decode("utf-8") if isinstance(k, (bytes, bytearray)) else str(k)
            if v is None:
                vs = ""
            elif isinstance(v, (bytes, bytearray)):
                vs = v.decode("utf-8", errors="replace")
            else:
                vs = str(v)
            out[ks] = vs
        except Exception:   # noqa: BLE001 — TXT decoding must never throw
            log.debug("dropping malformed TXT entry", exc_info=True)
    return out


def _peer_from_service_info(info, fallback_host: str) -> PeerInfo | None:
    """Build a PeerInfo from a zeroconf ServiceInfo. Returns None if the
    record is unusable (no address, no host)."""
    if info is None:
        return None
    txt = _decode_txt(getattr(info, "properties", None) or {})
    # Prefer the TXT-advertised hostname; fall back to the service-name stem.
    host = txt.get("host") or fallback_host
    if not host:
        return None
    # zeroconf 0.x: parsed_addresses() returns IP strings.
    ip = ""
    try:
        addrs: Iterable[str] = info.parsed_addresses()
    except Exception:
        addrs = []
    for a in addrs:
        # Prefer IPv4 for mosquitto bridging — most embedded brokers default to v4.
        if ":" not in a:
            ip = a
            break
    if not ip:
        # Fall back to the first address of any family.
        for a in addrs:
            ip = a
            break
    port = int(getattr(info, "port", DEFAULT_PORT) or DEFAULT_PORT)
    tools = [t.strip() for t in (txt.get("tools") or "").split(",") if t.strip()]
    return PeerInfo(
        host=host,
        ip=ip,
        port=port,
        tools=tools,
        role=txt.get("role", "pi"),
        version=txt.get("version", ""),
        dashboard_url=txt.get("dashboard_url", ""),
        last_seen=time.time(),
    )


class _Listener:
    """zeroconf.ServiceListener implementation. Pure-callback, no I/O of its
    own beyond querying ServiceInfo for the discovered name."""

    def __init__(self, zc, store: _PeerStore, own_host: str):
        self._zc = zc
        self._store = store
        self._own_host = own_host

    # zeroconf calls these from its background thread.
    def add_service(self, zc, type_, name):    # noqa: D401
        self._handle(zc, type_, name)

    def update_service(self, zc, type_, name):
        self._handle(zc, type_, name)

    def remove_service(self, zc, type_, name):  # noqa: D401
        try:
            host = name.split("." + type_, 1)[0]
            if host and host != self._own_host:
                self._store.remove(host)
                log.info("peer removed by mDNS: %s", host)
        except Exception:   # noqa: BLE001
            log.debug("remove_service failed", exc_info=True)

    def _handle(self, zc, type_, name):
        try:
            info = zc.get_service_info(type_, name, timeout=2000)
            fallback = name.split("." + type_, 1)[0]
            peer = _peer_from_service_info(info, fallback)
            if peer is None:
                return
            if peer.host == self._own_host:
                return    # Don't list ourselves.
            self._store.upsert(peer)
            log.debug("peer up: %s @ %s:%d tools=%s",
                      peer.host, peer.ip, peer.port, peer.tools)
        except Exception:   # noqa: BLE001
            log.debug("zeroconf add/update failed for %s", name, exc_info=True)


# ---------------------------------------------------------------- public API


def list_peers() -> list[PeerInfo]:
    """Snapshot of all currently-known peers (does NOT include self).

    Safe to call whether discovery is running or not — returns an empty list
    when the service was never started or failed to start.
    """
    return _STORE.list()


def is_running() -> bool:
    return _ZC is not None


def _resolve_manual_peer(spec: str) -> PeerInfo | None:
    """Turn a "host" or "host:port" string into a PeerInfo by resolving the
    hostname. Returns None on resolve failure.

    Manual peers are how we cross LAN boundaries (mDNS is link-local).
    Typical use: dad's pi seeds the NUC's Tailscale hostname so the two
    federate over the tailnet even though they're on different physical LANs.
    """
    spec = (spec or "").strip()
    if not spec:
        return None
    if ":" in spec:
        host, _, port_s = spec.rpartition(":")
        try:
            port = int(port_s)
        except ValueError:
            host = spec
            port = 8080
    else:
        host = spec
        port = 8080
    if not host:
        return None
    ip = ""
    try:
        ip = socket.gethostbyname(host)
    except Exception:   # noqa: BLE001 — DNS or Tailscale MagicDNS may be down
        log.debug("manual peer %s did not resolve; skipping this round", host, exc_info=True)
        return None
    # Strip any trailing dot (FQDN form) so the host matches what the peer advertises
    host_clean = host.rstrip(".").split(".", 1)[0]
    return PeerInfo(
        host=host_clean,
        ip=ip,
        port=port,
        tools=[],
        role="pi",
        version="",
        dashboard_url=f"http://{host}:{port}/",
        last_seen=time.time(),
    )


def _upsert_manual_peers() -> int:
    """Re-resolve every configured manual peer and upsert into the store.
    Called at start() and periodically from the prune loop so manual seeds
    keep their last_seen fresh (mDNS prune would otherwise drop them at TTL).

    Returns the count of peers successfully upserted this round.
    """
    n = 0
    for spec in list(_MANUAL_PEERS):
        peer = _resolve_manual_peer(spec)
        if peer is None:
            continue
        if peer.host == _OWN_HOST:
            continue  # don't seed ourselves
        _STORE.upsert(peer)
        n += 1
    return n


def start(loop: asyncio.AbstractEventLoop | None,
          app_meta: AppMeta,
          manual_peers: list[str] | None = None) -> bool:
    """Begin advertising this instance + browsing for peers.

    `loop` is the FastAPI event loop; used to schedule the periodic prune
    task. If None, prune runs on a background thread instead (useful for
    tests that aren't async).

    Returns True if both advertise + browse succeeded; False (and logs)
    otherwise. Either way, the rest of scanpi-v3 must keep running.
    """
    global _ZC, _BROWSER, _REGISTERED_INFO, _OWN_HOST, _PRUNE_TASK, _MANUAL_PEERS
    if _ZC is not None:
        log.warning("discovery.start() called twice; ignoring second call")
        return True

    # Store manual peer list module-globally so the prune loop can re-resolve
    # them periodically (each upsert refreshes last_seen, so the prune step
    # never drops them).
    _MANUAL_PEERS = list(manual_peers or [])
    _OWN_HOST = app_meta.host
    if _MANUAL_PEERS:
        n = _upsert_manual_peers()
        log.info("seeded %d manual peer(s) from config: %s", n, _MANUAL_PEERS)

    try:
        import zeroconf
    except ImportError:
        log.warning("zeroconf not installed; mDNS peer discovery disabled "
                    "(install with `pip install zeroconf`). Manual peers from "
                    "[federation] peers = [...] are still active.")
        # mDNS is disabled but manual peers (already seeded above) keep working.
        # Return True iff we have at least manual peers, else False.
        if _MANUAL_PEERS:
            # Set up a minimal prune loop so manual peers get periodically refreshed.
            if loop is not None:
                try:
                    _PRUNE_TASK = loop.create_task(_prune_loop_async(loop))
                except Exception:   # noqa: BLE001
                    log.exception("failed to schedule prune task")
            return True
        return False
    try:
        _ZC = zeroconf.Zeroconf()
    except Exception:   # noqa: BLE001 — Pi sometimes refuses to bind mDNS
        log.exception("zeroconf failed to initialise; peer discovery disabled")
        _ZC = None
        return False

    # Register our own service so peers can find us.
    advertised = False
    try:
        # ServiceInfo address must be packed bytes (IPv4 4-byte / IPv6 16-byte).
        ip = _own_ipv4()
        addresses = [socket.inet_aton(ip)] if ip else []
        info = zeroconf.ServiceInfo(
            type_=SERVICE_TYPE,
            name=f"{app_meta.host}.{SERVICE_TYPE}",
            addresses=addresses,
            port=app_meta.port,
            properties=app_meta.txt_record(),
            server=f"{app_meta.host}.local.",
        )
        _ZC.register_service(info)
        _REGISTERED_INFO = info
        advertised = True
        log.info("advertised %s on %s:%d (tools=%s, role=%s)",
                 app_meta.host, ip or "?", app_meta.port,
                 app_meta.tools, app_meta.role)
    except Exception:   # noqa: BLE001
        log.exception("failed to advertise mDNS service; browsing only")

    # Start browsing.
    browsing = False
    try:
        listener = _Listener(_ZC, _STORE, _OWN_HOST)
        _BROWSER = zeroconf.ServiceBrowser(_ZC, SERVICE_TYPE, listener)
        browsing = True
        log.info("browsing %s for peers", SERVICE_TYPE)
    except Exception:   # noqa: BLE001
        log.exception("failed to start mDNS browser")

    # Periodic prune. Prefer the asyncio loop so we don't grow another thread.
    if loop is not None:
        try:
            _PRUNE_TASK = loop.create_task(_prune_loop_async(loop))
        except Exception:   # noqa: BLE001
            log.exception("failed to schedule prune task; peers will not expire")
    return advertised and browsing


def stop() -> None:
    """Tear down advertising + browser. Safe to call when not started."""
    global _ZC, _BROWSER, _REGISTERED_INFO, _PRUNE_TASK
    if _PRUNE_TASK is not None:
        try:
            _PRUNE_TASK.cancel()
        except Exception:   # noqa: BLE001
            pass
        _PRUNE_TASK = None
    if _ZC is not None:
        try:
            if _REGISTERED_INFO is not None:
                try:
                    _ZC.unregister_service(_REGISTERED_INFO)
                except Exception:   # noqa: BLE001
                    log.debug("unregister_service failed", exc_info=True)
            _ZC.close()
        except Exception:   # noqa: BLE001
            log.debug("zeroconf close failed", exc_info=True)
    _ZC = None
    _BROWSER = None
    _REGISTERED_INFO = None
    _STORE.clear()
    log.info("peer discovery stopped")


# ---------------------------------------------------------------- internals


def _own_ipv4() -> str:
    """Best-effort local IPv4 address.

    We use the classic "UDP-to-public-IP-without-sending" trick so we get the
    LAN address that other peers can reach, not 127.0.0.1.
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # Doesn't actually send a packet, just selects the outbound interface.
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:   # noqa: BLE001
        return ""


async def _prune_loop_async(loop: asyncio.AbstractEventLoop) -> None:
    """Background coroutine that removes stale peers every _PRUNE_INTERVAL_S
    AND re-resolves manual peer seeds so they don't expire under prune."""
    try:
        while True:
            await asyncio.sleep(_PRUNE_INTERVAL_S)
            try:
                # Refresh manual peers FIRST — their last_seen gets bumped
                # before prune evaluates TTL, so configured peers never expire
                # just because mDNS would have dropped them.
                if _MANUAL_PEERS:
                    _upsert_manual_peers()
                dropped = _STORE.prune()
                for h in dropped:
                    log.info("peer expired (no advertisement in %.0fs): %s",
                             PEER_TTL_S, h)
            except Exception:   # noqa: BLE001
                log.exception("peer-prune iteration failed; continuing")
    except asyncio.CancelledError:
        pass


# Test hooks ---------------------------------------------------------------

def _reset_for_tests() -> None:
    """Reset module-level state so tests run independently. Internal use only."""
    global _ZC, _BROWSER, _REGISTERED_INFO, _PRUNE_TASK, _OWN_HOST
    _ZC = None
    _BROWSER = None
    _REGISTERED_INFO = None
    _PRUNE_TASK = None
    _OWN_HOST = ""
    _STORE.clear()
