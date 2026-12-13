#!/usr/bin/env bash
set -u

python3 - << 'PY'
import re
txt = open('/tmp/zero3w.dts', encoding='utf-8', errors='ignore').read()
for ph in ['0x13e', '0x150', '0x160']:
    for m in re.finditer(r'([^\n{};]+)\s*\{([^{}]*?phandle\s*=\s*<' + ph + r'>;[^{}]*?)\}', txt, re.S):
        print(f"=== PHANDLE {ph}: {m.group(1).strip()} ===")
        print(m.group(2).strip())

for m in re.finditer(r'pwm0@252701[0-4]\s*\{([^{}]*)\}', txt, re.S):
    print("=== PWM0_x ===")
    print(m.group(0).strip())
PY

echo "=== KERNEL AUDIO CONFIG ==="
grep -E "CONFIG_SND_SOC_DUMMY|CONFIG_SND_SIMPLE_CARD|CONFIG_SND_SUNXI|CONFIG_SND_SOC_MAX98357A|CONFIG_SND_SOC_ICS43432|CONFIG_SND_SOC_DMIC" /boot/config-5.15.147-sun60iw2 2>/dev/null || true
