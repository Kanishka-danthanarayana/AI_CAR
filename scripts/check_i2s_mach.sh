#!/usr/bin/env bash
set -u
python3 - << 'PY'
import re
txt = open('/tmp/zero3w.dts', encoding='utf-8', errors='ignore').read()
for pat in [r'i2s1_mach\s*\{.*?\n\t\t\};', r'i2s2_mach\s*\{.*?\n\t\t\};', r'i2s4_mach\s*\{.*?\n\t\t\};']:
    m = re.search(pat, txt, re.S)
    print(m.group(0) if m else "NOT FOUND")
PY
grep -E "CONFIG_SND_SOC_|CONFIG_SND_SUNXI" /boot/config-5.15.147-sun60iw2 | grep "=y\|=m"
