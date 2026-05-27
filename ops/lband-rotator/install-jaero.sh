#!/bin/bash
# install-jaero.sh — full source build of JAERO + all dependencies.
# Verified working on Ubuntu 22.04 / NUC 2026-05-26.
# Run once per host. ~15-30 min compile depending on CPU.

set -e

echo "=== Installing apt deps ==="
sudo apt-get update
sudo apt-get install -y \
    qtbase5-dev \
    qtmultimedia5-dev \
    libqt5multimedia5 \
    libqt5multimedia5-plugins \
    libqt5serialport5-dev \
    libqt5svg5-dev \
    qtbase5-dev-tools \
    qt5-qmake \
    libqcustomplot-dev \
    libzmq3-dev \
    cmake \
    build-essential \
    git \
    xvfb

cd ~

echo "=== Building libcorrect (forward error correction) ==="
if [ ! -d libcorrect ]; then
    git clone --depth 1 https://github.com/quiet/libcorrect.git
fi
cd libcorrect && mkdir -p build && cd build
cmake .. && make -j$(nproc) && sudo make install
sudo ldconfig
cd ~

echo "=== Building libacars (ACARS protocol library) ==="
if [ ! -d libacars ]; then
    git clone --depth 1 https://github.com/szpajder/libacars.git
fi
cd libacars && mkdir -p build && cd build
cmake .. && make -j$(nproc) && sudo make install
sudo ldconfig
cd ~

echo "=== Building qmqtt (Qt MQTT module) ==="
if [ ! -d qmqtt ]; then
    git clone --depth 1 https://github.com/emqx/qmqtt.git
fi
cd qmqtt && qmake && make -j$(nproc) && sudo make install
cd ~

echo "=== Cloning JFFT (JAERO sibling dep) ==="
if [ ! -d JFFT ]; then
    git clone --depth 1 https://github.com/jontio/JFFT.git
fi

echo "=== Cloning JAERO ==="
if [ ! -d JAERO ]; then
    git clone --recursive https://github.com/jontio/JAERO.git
fi
cd JAERO/JAERO

echo "=== Building JAERO ==="
qmake
make -j$(nproc)

echo
echo "=== DONE ==="
ls -la JAERO
echo "binary at: $(pwd)/JAERO"
echo
echo "To run headless: QT_QPA_PLATFORM=offscreen ./JAERO"
echo "Or with virtual display: xvfb-run ./JAERO"
echo "JAERO expects AUDIO input. For IQ files, you need to demod"
echo "to SSB audio first (gnuradio script), then feed to JAERO."
