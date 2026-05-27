#!/usr/bin/env python3
"""Feed a WAV file (or live stream) to JAERO's ZMQ audio receiver.

JAERO's GUI has a "ZMQ Network" audio source option. Configure it to
listen on tcp://127.0.0.1:5557 (PUB/SUB pattern), then run this script
pointing at your demoded AERO audio WAV to feed it.

Usage:
  jaero-zmq-feeder.py --wav /tmp/aero-1545600.wav
  jaero-zmq-feeder.py --wav /tmp/aero.wav --bind tcp://127.0.0.1:5557 --loop

JAERO expects raw audio samples (int16 mono at the rate it's configured
for, typically 12 kHz). This script reads the WAV and pushes frames
in chunks small enough for JAERO to process smoothly.
"""
import argparse
import sys
import time
import wave
from pathlib import Path

try:
    import zmq
except ImportError:
    print("FATAL: pyzmq not installed (apt install python3-zmq)", file=sys.stderr)
    sys.exit(1)


def feed(wav_path: Path, bind: str, loop: bool, chunk_ms: int):
    ctx = zmq.Context()
    sock = ctx.socket(zmq.PUB)
    sock.bind(bind)
    print(f"[feeder] bound to {bind}, waiting 1s for subscribers...")
    time.sleep(1)

    while True:
        wf = wave.open(str(wav_path), "rb")
        rate = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        chunk_frames = int(rate * chunk_ms / 1000)
        chunk_bytes = chunk_frames * channels * sampwidth
        print(f"[feeder] WAV: {rate} Hz, {channels}ch, {sampwidth*8}-bit, "
              f"sending in {chunk_ms} ms chunks ({chunk_frames} frames)")
        total = 0
        t0 = time.time()
        while True:
            data = wf.readframes(chunk_frames)
            if not data:
                break
            sock.send(data)
            total += len(data)
            time.sleep(chunk_ms / 1000.0)
        elapsed = time.time() - t0
        wf.close()
        print(f"[feeder] sent {total} bytes in {elapsed:.1f}s")
        if not loop:
            break
        print(f"[feeder] looping...")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", required=True, help="WAV file to feed")
    ap.add_argument("--bind", default="tcp://127.0.0.1:5557",
                    help="ZMQ PUB bind address (default tcp://127.0.0.1:5557)")
    ap.add_argument("--chunk-ms", type=int, default=100,
                    help="audio chunk size in ms (default 100)")
    ap.add_argument("--loop", action="store_true",
                    help="loop the WAV forever (default: one-shot)")
    args = ap.parse_args()
    feed(Path(args.wav), args.bind, args.loop, args.chunk_ms)


if __name__ == "__main__":
    main()
