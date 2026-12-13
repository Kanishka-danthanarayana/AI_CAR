#!/usr/bin/env bash
set -u

python3 - << 'PY'
import re

txt = open('/tmp/zero3w.dts', encoding='utf-8', errors='ignore').read()

for pat in [
    r'i2s0_plat@2532000\s*\{.*?\n\t\t\};',
    r'i2s0_mach\s*\{.*?\n\t\t\};',
    r'i2s3_plat@2535000\s*\{.*?\n\t\t\};',
    r'i2s3_mach\s*\{.*?\n\t\t\};',
    r'pwm-fan\s*\{.*?\n\t\t\};',
    r'spi@2543000\s*\{.*?\n\t\t\};',
    r'twi@2510000\s*\{.*?\n\t\t\};',
]:
    m = re.search(pat, txt, re.S)
    print("===", pat.split('\\')[0], "===")
    print(m.group(0) if m else "NOT FOUND")
PY

echo "=== INSTALLED PYTHON PACKAGES ==="
python3 - << 'PY'
for mod in ["cv2", "numpy", "PIL", "spidev", "smbus2", "smbus", "gpiod", "periphery", "sounddevice", "pyaudio", "onnxruntime"]:
    try:
        __import__(mod)
        print(f"{mod}: installed")
    except Exception as e:
        print(f"{mod}: NO ({e})")
PY
