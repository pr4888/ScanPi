#!/bin/bash
# Start JAERO with Qt VNC platform plugin so you can interact with its
# GUI remotely (no X11/Wayland needed on the host). Connect any VNC
# client to <host-ip>:5910 to use the JAERO GUI.

set -e

VNC_PORT="${VNC_PORT:-5910}"
VNC_SIZE="${VNC_SIZE:-1280x800}"
JAERO_BIN="${JAERO_BIN:-/home/t4/JAERO/JAERO/JAERO}"

if [ ! -x "$JAERO_BIN" ]; then
    echo "FATAL: JAERO binary not at $JAERO_BIN — run install-jaero.sh first" >&2
    exit 1
fi

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime-t4}"
mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"

# Kill any existing JAERO
pkill -f JAERO 2>/dev/null || true
sleep 1

# Run JAERO with VNC platform
echo "Starting JAERO with VNC GUI on port $VNC_PORT (size $VNC_SIZE)..."
QT_QPA_PLATFORM="vnc:port=${VNC_PORT}:size=${VNC_SIZE}" "$JAERO_BIN" > /tmp/jaero.log 2>&1 &
JAERO_PID=$!
sleep 3

# Verify port is listening
if ss -tlnp 2>/dev/null | grep -q ":${VNC_PORT} "; then
    echo
    echo "✅ JAERO running, VNC server on port $VNC_PORT"
    echo "   PID: $JAERO_PID"
    echo "   Log: /tmp/jaero.log"
    echo
    echo "Connect from a VNC viewer to:"
    ip -o -4 addr show | awk '{print "   "$4}' | grep -v 127.0 | cut -d/ -f1 | while read ip; do
        echo "   ${ip}:${VNC_PORT}"
    done
    echo
    echo "Inside JAERO GUI:"
    echo "  1. Audio Source → ZMQ Network (or File if available)"
    echo "  2. ZMQ address: tcp://127.0.0.1:5557"
    echo "  3. Then run: jaero-zmq-feeder.py --wav /tmp/aero-1545600.wav"
    echo
    echo "Or feed live from rotator AERO IQ via iq2aero-audio.py → wav → feeder."
else
    echo "ERROR: VNC port $VNC_PORT not listening — JAERO failed to start"
    echo "Log tail:"
    tail -15 /tmp/jaero.log
    exit 1
fi
