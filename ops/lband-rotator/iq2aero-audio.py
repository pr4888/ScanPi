#!/usr/bin/env python3
"""IQ → AERO audio demod bridge.

Reads raw uint8 IQ samples (from rtl_sdr capture), downconverts a target
AERO sub-channel to baseband audio, writes a WAV file that JAERO can
consume in its 'load from file' mode.

Pipeline:
  1. Load IQ (uint8, interleaved I/Q)
  2. Convert to complex64 baseband samples
  3. Frequency-shift target sub-channel to DC (or +2.4 kHz audio center)
  4. Low-pass filter (~5 kHz)
  5. Decimate to 12 kHz audio rate
  6. Take real part → 16-bit WAV at 12 kHz mono

Usage:
  iq2aero-audio.py --in aero-iq.bin --sample-rate 1024000 \\
       --center 1546000000 --target 1545600000 \\
       --out aero-1545600.wav [--limit-mb 50]

Standard AERO sub-channels to try (US/Atlantic):
  1545.15, 1545.35, 1545.50, 1545.60, 1545.85, 1545.95, 1546.00,
  1546.35, 1546.50, 1546.75 MHz
"""
import argparse
import sys
import wave
import time
from pathlib import Path

try:
    import numpy as np
except ImportError:
    print("FATAL: numpy not installed (apt install python3-numpy)", file=sys.stderr)
    sys.exit(1)

try:
    from scipy import signal as sps
except ImportError:
    print("FATAL: scipy not installed (apt install python3-scipy)", file=sys.stderr)
    sys.exit(1)


def demod(iq_path: Path, sample_rate: int, center_hz: int, target_hz: int,
          out_wav: Path, audio_rate: int = 12000, limit_mb: int = 0,
          audio_offset_hz: float = 2400.0):
    """Demod target AERO sub-channel from IQ to audio WAV."""
    offset_hz = target_hz - center_hz   # how far target is from RX center
    decim = sample_rate // audio_rate
    actual_audio_rate = sample_rate // decim
    print(f"[demod] IQ:{iq_path} → audio:{out_wav}")
    print(f"[demod] center={center_hz/1e6:.4f} MHz, target={target_hz/1e6:.4f} MHz, "
          f"offset={offset_hz/1e3:.1f} kHz")
    print(f"[demod] sample_rate={sample_rate}, decim={decim}, audio_rate={actual_audio_rate}")

    # Chunk-process to handle large files
    chunk_samples = 1_048_576   # 1M complex samples ≈ 2 MB IQ
    bytes_per_chunk = chunk_samples * 2

    file_size = iq_path.stat().st_size
    if limit_mb > 0:
        file_size = min(file_size, limit_mb * 1024 * 1024)
    print(f"[demod] processing {file_size/1e6:.1f} MB")

    # Pre-design lowpass filter once
    cutoff = audio_rate * 0.4   # 80% of Nyquist for safety
    taps = sps.firwin(64, cutoff, fs=sample_rate)

    # State carried across chunks
    phase_acc = 0.0
    phase_inc = -2.0 * np.pi * (offset_hz - audio_offset_hz) / sample_rate

    # WAV output
    wf = wave.open(str(out_wav), "wb")
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(actual_audio_rate)

    # Filter state
    zi = sps.lfilter_zi(taps, 1.0).astype(np.complex64) * 0

    bytes_read = 0
    t0 = time.time()
    samples_written = 0
    with iq_path.open("rb") as fh:
        while bytes_read < file_size:
            this_read = min(bytes_per_chunk, file_size - bytes_read)
            raw = fh.read(this_read)
            if not raw:
                break
            bytes_read += len(raw)
            # uint8 IQ → complex
            data = np.frombuffer(raw, dtype=np.uint8)
            if len(data) % 2 != 0:
                data = data[:-1]
            iq = (data[0::2].astype(np.float32) - 127.5) / 127.5 + \
                 1j * ((data[1::2].astype(np.float32) - 127.5) / 127.5)
            iq = iq.astype(np.complex64)

            # Frequency shift
            n = len(iq)
            phase = phase_acc + np.arange(n, dtype=np.float64) * phase_inc
            phase_acc = (phase_acc + n * phase_inc) % (2 * np.pi)
            shifted = (iq * np.exp(1j * phase).astype(np.complex64))

            # Lowpass + decimate
            filtered, zi = sps.lfilter(taps, 1.0, shifted, zi=zi)
            decimated = filtered[::decim]

            # Real part → int16
            real = np.real(decimated)
            # Normalize to int16 range
            max_amp = np.max(np.abs(real)) or 1.0
            int16 = np.clip(real / max_amp * 30000, -32767, 32767).astype(np.int16)
            wf.writeframes(int16.tobytes())
            samples_written += len(int16)

            if bytes_read % (50 * 1024 * 1024) < bytes_per_chunk:
                pct = bytes_read / file_size * 100
                rate = bytes_read / (time.time() - t0) / 1e6
                print(f"[demod]   {pct:.1f}% ({bytes_read/1e6:.1f}/{file_size/1e6:.1f} MB, "
                      f"{rate:.1f} MB/s real-time={rate/(sample_rate*2/1e6):.1f}x)")

    wf.close()
    duration_s = samples_written / actual_audio_rate
    out_size_mb = out_wav.stat().st_size / 1e6
    print(f"[demod] DONE — wrote {duration_s:.1f}s of audio ({out_size_mb:.1f} MB)")
    print(f"[demod] feed {out_wav} to JAERO (file input mode)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="in_path", required=True, help="raw uint8 IQ file from rtl_sdr")
    ap.add_argument("--sample-rate", type=int, default=1024000, help="IQ sample rate Hz")
    ap.add_argument("--center", type=int, required=True, help="IQ center freq Hz")
    ap.add_argument("--target", type=int, required=True, help="AERO sub-channel freq Hz to demod")
    ap.add_argument("--out", required=True, help="output WAV path")
    ap.add_argument("--audio-rate", type=int, default=12000, help="audio output rate Hz")
    ap.add_argument("--audio-offset", type=float, default=2400.0,
                    help="where in audio band to place the signal (Hz, default 2.4kHz)")
    ap.add_argument("--limit-mb", type=int, default=0,
                    help="cap input bytes (0=all) — for fast testing")
    args = ap.parse_args()
    demod(Path(args.in_path), args.sample_rate, args.center, args.target,
          Path(args.out), args.audio_rate, args.limit_mb, args.audio_offset)


if __name__ == "__main__":
    main()
