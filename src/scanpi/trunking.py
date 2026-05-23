"""Trunking support — P25/DMR trunking via OP25 integration."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from pathlib import Path

from .config import ScanConfig
from .db import ScanPiDB

log = logging.getLogger("scanpi.trunking")

# multi_rx logs the system identity once it locks the control channel, in
# variants like:
#   "nac=0x3a6 wacn=0xbee00 sysid=0x3a9"
#   "TSBK0X3B osp_sys NAC 0x3a6 WACN 0xbee00 SYSID 0x3a9"
# Capture any of NAC/WACN/SYSID independently so we don't need a single
# canonical phrase.
_NAC_RE   = re.compile(r"\bnac[=:\s]+0x([0-9a-f]+)", re.IGNORECASE)
_WACN_RE  = re.compile(r"\bwacn[=:\s]+0x([0-9a-f]+)", re.IGNORECASE)
_SYSID_RE = re.compile(r"\bsysid[=:\s]+0x([0-9a-f]+)", re.IGNORECASE)

# Known P25 control channel bands (US)
P25_BANDS = [
    (769_000_000, 775_000_000, "700 MHz rebanded"),
    (851_000_000, 869_000_000, "800 MHz conventional/trunked"),
    (935_000_000, 940_000_000, "900 MHz trunked"),
]


class TrunkingManager:
    """Manages P25 trunking decoder (OP25) for police/fire/EMS."""

    def __init__(self, cfg: ScanConfig, db: ScanPiDB):
        self.cfg = cfg
        self.db = db
        self._op25_proc: asyncio.subprocess.Process | None = None
        self._running = False
        self._op25_dir: Path | None = None
        self._config_dir = cfg.data_dir / "trunking"
        self._config_dir.mkdir(parents=True, exist_ok=True)

    def detect_op25(self) -> bool:
        """Check if OP25 is installed."""
        candidates = [
            Path.home() / "op25" / "op25" / "gr-op25_repeater" / "apps",
            Path("/opt/op25/op25/gr-op25_repeater/apps"),
        ]
        for p in candidates:
            if (p / "multi_rx.py").exists():
                self._op25_dir = p
                log.info(f"OP25 found at: {p}")
                return True
        log.warning("OP25 not installed — trunking unavailable. Install: https://github.com/boatbod/op25")
        return False

    async def discover_control_channels(self, identify: bool = False,
                                        identify_timeout: float = 30.0) -> list[dict]:
        """Scan P25 bands for control channels (always-transmitting, high duty cycle).

        identify: if True, after the cheap rtl_fm heuristic confirms a candidate,
            run identify_p25_system() to learn NAC/WACN/SYSID. Adds up to
            identify_timeout seconds per candidate. Stops at the first
            fully-identified system in a band.
        """
        discovered = []

        for band_start, band_end, band_name in P25_BANDS:
            log.info(f"Scanning for P25 control channels in {band_name} ({band_start/1e6:.0f}-{band_end/1e6:.0f} MHz)")

            # Get frequencies we already discovered in these bands
            freqs = self.db.get_frequencies()
            candidates = [
                f for f in freqs
                if band_start <= f["freq_hz"] <= band_end
                and (f.get("peak_power_db") or -99) > -30  # reasonably strong
            ]

            if not candidates:
                continue

            # Sort by power — control channels are usually strongest
            candidates.sort(key=lambda f: -(f.get("peak_power_db") or -99))

            # Test top candidates for continuous transmission
            for freq_info in candidates[:10]:
                freq_hz = freq_info["freq_hz"]
                is_control = await self._test_control_channel(freq_hz)
                if not is_control:
                    continue
                entry = {
                    "freq_hz": freq_hz,
                    "freq_mhz": freq_hz / 1e6,
                    "band": band_name,
                    "power_db": freq_info.get("peak_power_db", -99),
                }
                if identify:
                    sys_id = await self.identify_p25_system(freq_hz, timeout=identify_timeout)
                    if sys_id is None:
                        # heuristic said CC but multi_rx couldn't pull system params
                        # — likely a false positive (data link, paging, etc.). Skip.
                        log.info(f"discarding {freq_hz/1e6:.5f} — heuristic-positive but no P25 system id")
                        continue
                    entry.update(sys_id)
                discovered.append(entry)
                log.info(f"P25 control channel: {freq_hz/1e6:.4f} MHz ({band_name})"
                         + (f" nac={entry.get('nac')} wacn={entry.get('wacn')} sysid={entry.get('sysid')}" if identify else ""))
                if identify:
                    break  # one system per band is enough for a starter config

        return discovered

    async def _test_control_channel(self, freq_hz: int) -> bool:
        """Test if a frequency is a P25 control channel (continuous digital signal)."""
        # Capture 2 seconds and check for continuous transmission
        cmd = [
            "rtl_fm", "-f", str(freq_hz), "-M", "fm", "-s", "48000",
            "-g", "40", "-p", str(self.cfg.sdr_ppm), "-d", str(self.cfg.sdr_device),
            "-",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            data = await asyncio.wait_for(proc.stdout.read(48000 * 2 * 2), timeout=5)
            proc.kill()
            await proc.wait()

            if len(data) < 48000:
                return False

            import numpy as np
            samples = np.frombuffer(data, dtype=np.int16).astype(np.float32)

            # Control channels have:
            # 1. High energy (always transmitting)
            rms = np.sqrt(np.mean(samples ** 2))
            if rms < 500:  # too quiet
                return False

            # 2. High zero-crossing rate (digital modulation)
            zcr = np.sum(np.abs(np.diff(np.sign(samples))) > 0) / len(samples)
            if zcr < 0.2:  # too low for digital
                return False

            # 3. Low amplitude variance (constant envelope like C4FM)
            envelope = np.abs(samples)
            amp_var = envelope.std() / (envelope.mean() + 1e-10)
            if amp_var > 0.5:  # too variable for constant envelope
                return False

            return True

        except Exception as e:
            log.debug(f"Control channel test failed for {freq_hz}: {e}")
            return False

    async def identify_p25_system(self, freq_hz: int, timeout: float = 30.0) -> dict | None:
        """Probe a candidate control channel and read multi_rx output for NAC/WACN/SYSID.

        Returns {"nac","wacn","sysid"} (each "0xNNN" hex strings) once all three
        are seen, or None on timeout. Used to auto-identify a P25 system before
        committing the freq to a long-running trunking config.
        """
        if not self._op25_dir:
            if not self.detect_op25():
                return None

        # Minimal probe config: one freq, wildcard NAC so multi_rx accepts any
        # network. The system-status broadcasts arrive on the control channel
        # within a few seconds of lock.
        probe_path = self._config_dir / "probe.json"
        probe_cfg = self._build_multi_rx_config(
            control_freqs_hz=[freq_hz],
            system_name="Probe",
            sysname_tag="probe",
            nac="0", wacn="0", sysid="0",
            tgid_tags_file=None,
        )
        probe_path.write_text(json.dumps(probe_cfg, indent=2))

        cmd = ["python3", "-u", "multi_rx.py", "-v", "2", "-c", str(probe_path)]
        log.info(f"identify_p25_system probing {freq_hz/1e6:.5f} MHz (timeout={timeout}s)")
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(self._op25_dir),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )

        found = {}
        try:
            async def _reader():
                while not (("nac" in found) and ("wacn" in found) and ("sysid" in found)):
                    line = await proc.stdout.readline()
                    if not line:
                        return
                    text = line.decode(errors="replace")
                    for key, rx in (("nac", _NAC_RE), ("wacn", _WACN_RE), ("sysid", _SYSID_RE)):
                        if key not in found:
                            m = rx.search(text)
                            if m:
                                found[key] = "0x" + m.group(1).lower()
            await asyncio.wait_for(_reader(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                proc.kill()

        if {"nac", "wacn", "sysid"}.issubset(found):
            log.info(f"identified P25 system at {freq_hz/1e6:.5f}: {found}")
            return found
        log.info(f"could not identify P25 system at {freq_hz/1e6:.5f} (got {found})")
        return None

    def _build_multi_rx_config(self, *, control_freqs_hz: list[int],
                               system_name: str, sysname_tag: str,
                               nac: str, wacn: str, sysid: str,
                               tgid_tags_file: str | None) -> dict:
        """Return a multi_rx config dict matching the boatbod schema.

        Shape mirrors clmrn_cfg.json (known-good on real CSWN P25 site): one
        channel per system (NOT one channel per CC), with all control freqs
        in trunking.chans[].control_channel_list.
        """
        control_list = ",".join(f"{f/1e6:.5f}" for f in control_freqs_hz)
        gain = self.cfg.sdr_gain if self.cfg.sdr_gain != "auto" else "40"
        return {
            "channels": [{
                "name": system_name,
                "device": "sdr0",
                "trunking_sysname": sysname_tag,
                "meta_stream_name": "",
                "demod_type": "cqpsk",
                "cqpsk_tracking": True,
                "tracking_threshold": 120,
                "tracking_feedback": 0.75,
                "destination": "udp://127.0.0.1:2345",
                "excess_bw": 0.2,
                "filter_type": "rc",
                "if_rate": 24000,
                "plot": "",
                "symbol_rate": 4800,
                "enable_analog": "off",
                "blacklist": "",
                "whitelist": "",
                "crypt_keys": "",
            }],
            "devices": [{
                "args": f"rtl={self.cfg.sdr_device}",
                "gains": f"LNA:{gain}",
                "gain_mode": False,
                "name": "sdr0",
                "offset": 0,
                "ppm": float(self.cfg.sdr_ppm),
                "rate": 2400000,
                "usable_bw_pct": 0.85,
                "tunable": True,
            }],
            "trunking": {
                "module": "tk_p25.py",
                "chans": [{
                    "sysname": sysname_tag,
                    "nac": nac,
                    "wacn": wacn,
                    "sysid": sysid,
                    "control_channel_list": control_list,
                    "tgid_tags_file": tgid_tags_file or "",
                    "whitelist": "",
                    "blacklist": "",
                    "tdma_cc": False,
                    "crypt_behavior": 2,
                }],
            },
            "audio": {
                "module": "sockaudio.py",
                "instances": [{
                    "instance_name": "audio0",
                    "device_name": "null",
                    "udp_port": 23456,
                    "audio_gain": 1.0,
                    "number_channels": 1,
                }],
            },
            "terminal": {
                "module": "terminal.py",
                "terminal_type": "http:0.0.0.0:8081",
            },
        }

    def generate_op25_config(self, control_channels: list[dict],
                             system_name: str = "Local",
                             nac: str = "0", wacn: str = "0", sysid: str = "0") -> Path:
        """Generate OP25 multi_rx config for discovered control channels.

        control_channels: list of {"freq_hz": int, ...} dicts from
            discover_control_channels(). All listed freqs go into one trunked
            system's control_channel_list.
        nac/wacn/sysid: hex-string identifiers ("0x3a6", etc). Pass "0" to let
            multi_rx accept any system on the CC — only useful for one-shot
            probing. For real long-running configs, run identify_p25_system()
            first to learn them.
        """
        sysname_tag = re.sub(r"[^A-Za-z0-9_]+", "_", system_name) or "System"
        config = self._build_multi_rx_config(
            control_freqs_hz=[ch["freq_hz"] for ch in control_channels],
            system_name=system_name,
            sysname_tag=sysname_tag,
            nac=nac, wacn=wacn, sysid=sysid,
            tgid_tags_file="talkgroups.tsv",
        )
        config_path = self._config_dir / "scanpi_trunking.json"
        config_path.write_text(json.dumps(config, indent=2))

        # Also create empty talkgroup file for labeling
        tg_path = self._config_dir / "talkgroups.tsv"
        if not tg_path.exists():
            tg_path.write_text(
                "# Talkgroup\tTag\tDescription\n"
                "# Add talkgroups here as you discover them\n"
                "# Format: TGID<tab>TAG<tab>Description\n"
            )

        log.info(f"OP25 config generated: {config_path} (nac={nac} wacn={wacn} sysid={sysid})")
        return config_path

    async def start_op25(self, config_path: Path | None = None):
        """Start OP25 multi_rx.py for P25 trunking."""
        if not self._op25_dir:
            if not self.detect_op25():
                return

        config_path = config_path or self._config_dir / "scanpi_trunking.json"
        if not config_path.exists():
            log.error(f"OP25 config not found: {config_path}")
            return

        cmd = [
            "python3", "-u", "multi_rx.py",
            "-v", "2",
            "-c", str(config_path),
        ]

        log.info(f"Starting OP25: {' '.join(cmd)}")
        self._running = True

        try:
            self._op25_proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self._op25_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )

            # Read OP25 output and log talkgroup activity
            async for line in self._op25_proc.stdout:
                if not self._running:
                    break
                text = line.decode().strip()
                if text:
                    self._parse_op25_output(text)

        except Exception as e:
            log.error(f"OP25 error: {e}")
        finally:
            self._running = False

    def _parse_op25_output(self, line: str):
        """Parse OP25 output for talkgroup activity."""
        # OP25 multi_rx outputs voice channel grants, talkgroup IDs
        if "voice update" in line.lower() or "tg=" in line.lower():
            self.db.log_event("trunking_activity", detail=line[:200])

    async def stop_op25(self):
        """Stop OP25."""
        self._running = False
        if self._op25_proc:
            self._op25_proc.terminate()
            try:
                await asyncio.wait_for(self._op25_proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._op25_proc.kill()
            self._op25_proc = None
            log.info("OP25 stopped")

    def get_status(self) -> dict:
        return {
            "op25_installed": self._op25_dir is not None,
            "op25_running": self._op25_proc is not None and self._op25_proc.returncode is None,
            "config_exists": (self._config_dir / "scanpi_trunking.json").exists(),
            "talkgroups_file": str(self._config_dir / "talkgroups.tsv"),
        }
