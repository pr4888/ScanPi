"""mosquitto bridge auto-config — watches discovered peers and maintains
one-way `subscribe` bridge configs under /etc/mosquitto/conf.d/.

Per docs/federation.md, federation is progressive enhancement. If the
broker config directory isn't writable (running unprivileged, podman,
dev box), the module logs once and disables itself — scanpi-v3 must keep
running.

Configuration:
  * SCANPI_BRIDGE_CONFD       — override /etc/mosquitto/conf.d (useful for
                                tests + non-root dev).
  * SCANPI_AUTO_REBIND_MOSQUITTO=1 — opt in to rewriting a
                                127.0.0.1-only listener to 0.0.0.0. Default
                                off — we never silently mutate the user's
                                broker config.
  * SCANPI_BRIDGE_RELOAD_CMD  — override the reload command (default:
                                `systemctl reload mosquitto`). Tests
                                substitute this with a no-op.

Public API:
  * sync(peers)   — idempotent: writes confs for new peers, removes confs
                    for peers that have disappeared, reloads if anything
                    changed.
  * check_listener_binding()  — inspect /etc/mosquitto/conf.d/scanpi.conf
                    for the localhost-only foot-gun.
  * enabled()     — False if the conf.d isn't writable (call once at
                    startup before scheduling sync()).
  * confd_path()  — currently-effective conf.d path.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)

DEFAULT_CONFD = "/etc/mosquitto/conf.d"
PEER_CONF_PREFIX = "peer-"
PEER_CONF_SUFFIX = ".conf"

# Marker line we add to every conf we write — used as a safety check so
# sync() never deletes a conf it didn't write (in case the operator put
# something hand-crafted in the same directory).
_MANAGED_MARKER = "# managed-by: scanpi.federation.bridge"

# scanpi2's mosquitto today binds 127.0.0.1 only. Detect that exact pattern.
_LOCALHOST_LISTENER_RE = re.compile(
    r"^\s*listener\s+(\d+)\s+(localhost|127\.0\.0\.1)\s*$",
    re.MULTILINE,
)


def confd_path() -> Path:
    """Return the configured conf.d path (env override honoured)."""
    return Path(os.environ.get("SCANPI_BRIDGE_CONFD", DEFAULT_CONFD))


def enabled() -> bool:
    """True iff we can both write into the conf.d AND it exists.

    Logs the first time we detect we're disabled so the operator sees
    *why* federation isn't bridging on this host.
    """
    p = confd_path()
    try:
        if not p.exists():
            log.warning("mosquitto bridge disabled: %s does not exist", p)
            return False
        if not os.access(p, os.W_OK):
            log.warning("mosquitto bridge disabled: %s not writable "
                        "(running unprivileged? podman?)", p)
            return False
        return True
    except Exception:   # noqa: BLE001
        log.exception("mosquitto bridge: enabled() check failed; disabling")
        return False


# ---------------------------------------------------------------- conf I/O


def _peer_conf_path(peer_host: str) -> Path:
    """Path to a peer's bridge conf. Sanitises the hostname to a safe
    filename — we never want to read arbitrary peer-supplied paths."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", peer_host)
    return confd_path() / f"{PEER_CONF_PREFIX}{safe}{PEER_CONF_SUFFIX}"


def _render_peer_conf(peer_host: str, peer_ip: str, peer_port: int = 1883) -> str:
    """Render the one-way subscribe bridge stanza for a peer.

    Topic pattern intentionally matches the design doc: every event a peer
    publishes is prefixed with `scanpi/<source_host>/`, so subscribing to
    `scanpi/<peerhost>/#` pulls everything from that peer (and only that
    peer) into the local broker. `try_private false` keeps the bridge
    visible to local clients; `cleansession true` is fine for an event
    stream where missed messages aren't worth queueing.
    """
    return (
        f"{_MANAGED_MARKER}\n"
        f"connection peer-{peer_host}\n"
        f"address {peer_ip}:{peer_port}\n"
        f"topic scanpi/{peer_host}/# in 0\n"
        f"try_private false\n"
        f"cleansession true\n"
        f"notifications false\n"
        f"start_type automatic\n"
    )


def _write_conf(path: Path, body: str) -> bool:
    """Write atomically; returns True if the file changed."""
    try:
        if path.exists() and path.read_text() == body:
            return False
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(body)
        tmp.replace(path)
        return True
    except Exception:   # noqa: BLE001
        log.exception("failed to write %s", path)
        return False


def _is_managed_conf(path: Path) -> bool:
    """True iff `path` looks like a conf this module wrote."""
    try:
        head = path.read_text(errors="replace").splitlines()[:3]
        return any(_MANAGED_MARKER in line for line in head)
    except Exception:   # noqa: BLE001
        return False


def _delete_conf(path: Path) -> bool:
    """Remove a peer conf we previously wrote. Refuses to delete files we
    didn't write (no marker)."""
    try:
        if not path.exists():
            return False
        if not _is_managed_conf(path):
            log.warning("refusing to remove %s — no scanpi marker, "
                        "looks hand-crafted", path)
            return False
        path.unlink()
        return True
    except Exception:   # noqa: BLE001
        log.exception("failed to remove %s", path)
        return False


# ---------------------------------------------------------------- reload


def _reload_cmd() -> list[str]:
    raw = os.environ.get("SCANPI_BRIDGE_RELOAD_CMD",
                         "systemctl reload mosquitto")
    return shlex.split(raw)


def _reload_mosquitto() -> bool:
    """Best-effort reload. Returns True on success; logs on failure but
    does not raise (a failed reload doesn't justify crashing scanpi-v3)."""
    cmd = _reload_cmd()
    if not cmd:
        log.debug("empty reload command; skipping")
        return False
    if not shutil.which(cmd[0]):
        log.warning("mosquitto reload skipped: %s not on PATH "
                    "(set SCANPI_BRIDGE_RELOAD_CMD or install mosquitto)",
                    cmd[0])
        return False
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=10)
        if result.returncode != 0:
            log.warning("mosquitto reload failed (rc=%d): %s",
                        result.returncode,
                        (result.stderr or b"").decode("utf-8", "replace").strip())
            return False
        log.info("mosquitto bridges reloaded")
        return True
    except Exception:   # noqa: BLE001
        log.exception("mosquitto reload errored; continuing without reload")
        return False


# ---------------------------------------------------------------- localhost-listener fixup


def check_listener_binding(scanpi_conf: Path | None = None) -> dict:
    """Inspect /etc/mosquitto/conf.d/scanpi.conf for the localhost-only
    foot-gun. Returns a dict describing what was found and what (if
    anything) was done.

    Behaviour:
      * If no localhost listener is detected → status `ok`.
      * If detected and SCANPI_AUTO_REBIND_MOSQUITTO != "1" → status
        `warning` and a clear log line so the operator knows federation
        will not work until they opt in.
      * If detected and the opt-in env var is set → rewrite, attempt
        reload, status `rewrote`.

    Pass `scanpi_conf` explicitly for tests; defaults to
    `<confd>/scanpi.conf`.
    """
    path = scanpi_conf or (confd_path() / "scanpi.conf")
    out: dict = {"path": str(path), "status": "ok", "rewrote": False}
    try:
        if not path.exists():
            out["status"] = "no_config"
            return out
        original = path.read_text()
    except Exception:   # noqa: BLE001
        log.exception("could not read %s", path)
        out["status"] = "unreadable"
        return out

    match = _LOCALHOST_LISTENER_RE.search(original)
    if not match:
        return out

    port = match.group(1)
    out["detected_port"] = port

    if os.environ.get("SCANPI_AUTO_REBIND_MOSQUITTO") != "1":
        log.warning(
            "%s binds mosquitto to %s only — federation bridges from peers "
            "will fail to connect. Set SCANPI_AUTO_REBIND_MOSQUITTO=1 to "
            "have scanpi rewrite this to `listener %s` (all interfaces).",
            path, match.group(2), port,
        )
        out["status"] = "warning"
        return out

    # Opt-in: rewrite + reload.
    rewritten = _LOCALHOST_LISTENER_RE.sub(f"listener {port}", original)
    if rewritten == original:
        out["status"] = "noop"
        return out
    try:
        # Back up the original once, never overwrite an existing .bak.
        backup = path.with_suffix(path.suffix + ".scanpi-bak")
        if not backup.exists():
            backup.write_text(original)
        path.write_text(rewritten)
        out["rewrote"] = True
        out["status"] = "rewrote"
        log.warning("rewrote %s — listener now binds all interfaces (was %s)",
                    path, match.group(2))
        _reload_mosquitto()
        return out
    except Exception:   # noqa: BLE001
        log.exception("failed to rewrite %s", path)
        out["status"] = "rewrite_failed"
        return out


# ---------------------------------------------------------------- sync


def _list_existing_peer_confs() -> dict[str, Path]:
    """Map peer hostname (filename minus prefix/suffix) → conf path, for
    every managed conf currently in the directory."""
    out: dict[str, Path] = {}
    try:
        for p in confd_path().iterdir():
            name = p.name
            if not (name.startswith(PEER_CONF_PREFIX)
                    and name.endswith(PEER_CONF_SUFFIX)):
                continue
            if not _is_managed_conf(p):
                continue
            host = name[len(PEER_CONF_PREFIX):-len(PEER_CONF_SUFFIX)]
            out[host] = p
    except Exception:   # noqa: BLE001
        log.exception("failed to scan %s", confd_path())
    return out


def sync(peers: Iterable) -> dict:
    """Reconcile on-disk peer confs with the current set of discovered peers.

    Idempotent: calling repeatedly with the same peer set is a no-op (no
    writes, no reload). Reloads mosquitto exactly once per call iff
    anything changed.

    `peers` is an iterable of objects with `.host`, `.ip` attributes
    (typically `PeerInfo` from discovery.py). We accept any duck-typed
    object so callers don't have to import the dataclass.

    Returns a dict: `{added: [...], removed: [...], reloaded: bool}`.
    """
    summary = {"added": [], "removed": [], "reloaded": False}
    if not enabled():
        return summary

    # Build the desired set, filtering out peers we can't bridge to.
    desired: dict[str, tuple[str, int]] = {}
    for p in peers:
        host = getattr(p, "host", "") or ""
        ip = getattr(p, "ip", "") or ""
        port = int(getattr(p, "mqtt_port", 0) or 1883)
        if not host or not ip:
            log.debug("skipping peer with missing host/ip: %r", p)
            continue
        desired[host] = (ip, port)

    existing = _list_existing_peer_confs()
    changed = False

    # Add or update bridges for currently-known peers.
    for host, (ip, port) in desired.items():
        path = _peer_conf_path(host)
        body = _render_peer_conf(host, ip, port)
        if _write_conf(path, body):
            changed = True
            summary["added"].append(host)
            log.info("bridge config written for peer %s -> %s:%d", host, ip, port)

    # Remove bridges for peers we no longer see.
    for host, path in existing.items():
        if host not in desired:
            if _delete_conf(path):
                changed = True
                summary["removed"].append(host)
                log.info("bridge config removed for peer %s", host)

    if changed:
        summary["reloaded"] = _reload_mosquitto()
    return summary


# ---------------------------------------------------------------- bg task helper


async def run_sync_loop(get_peers, interval_s: float = 10.0,
                        on_iter_error=None) -> None:
    """Background loop that calls `sync(get_peers())` every `interval_s`.

    `get_peers` is a callable returning the current peer list (usually
    `discovery.list_peers`). `on_iter_error` is an optional callback
    receiving the exception (used by tests).
    """
    import asyncio
    # Run a startup detection of the localhost-listener foot-gun once.
    try:
        check_listener_binding()
    except Exception:   # noqa: BLE001
        log.exception("check_listener_binding() failed at startup")
    try:
        while True:
            try:
                sync(get_peers() or [])
            except Exception as e:   # noqa: BLE001
                log.exception("bridge.sync iteration failed; continuing")
                if on_iter_error:
                    try:
                        on_iter_error(e)
                    except Exception:   # noqa: BLE001
                        log.debug("on_iter_error callback failed", exc_info=True)
            await asyncio.sleep(interval_s)
    except asyncio.CancelledError:
        return
