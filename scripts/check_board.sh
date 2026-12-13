#!/usr/bin/env bash
set -u

echo "=== OS & CPU ==="
cat /etc/os-release
lscpu | head -n 20
free -h
df -h /

echo ""
echo "=== BOOT & OVERLAYS ==="
ls -la /boot
cat /boot/orangepiEnv.txt 2>/dev/null || true
ls /boot/dtb*/allwinner/overlay 2>/dev/null | head -n 80 || true

echo ""
echo "=== DEVICE NODES ==="
ls -la /dev/i2c* /dev/spidev* /dev/gpiochip* /dev/video* 2>/dev/null || true
ls -la /sys/class/pwm/ 2>/dev/null || true

echo ""
echo "=== AUDIO ==="
aplay -l 2>/dev/null || true
arecord -l 2>/dev/null || true

echo ""
echo "=== TOOLS & PYTHON ==="
python3 --version
command -v gpio gpioinfo gpioset i2cdetect ffmpeg pip3 || true
gpio readall 2>/dev/null || true

echo ""
echo "=== NETWORK ==="
ip route
curl -I -s --max-time 4 https://deb.debian.org | head -n 5 || true
