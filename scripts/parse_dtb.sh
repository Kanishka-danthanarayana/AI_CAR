#!/usr/bin/env bash
set -u
dtc -I dtb -O dts /boot/dtb/allwinner/sun60i-a733-orangepi-zero3w.dtb > /tmp/zero3w.dts 2>/dev/null

python3 - << 'PY'
import re

txt = open('/tmp/zero3w.dts', encoding='utf-8', errors='ignore').read()

print("=== SYMBOLS FOR PWM / TWI / SPI / I2S ===")
m = re.search(r'__symbols__\s*\{(.*?)\};', txt, re.S)
if m:
    for line in m.group(1).splitlines():
        if any(k in line for k in ('pwm', 'twi', 'spi3', 'i2s', 'audio', 'codec')):
            print(line.strip())

print("\n=== PINCTRL NODES MATCHING PB/PC/PD/PE/PL/PWM/TWI/SPI3/I2S ===")
for block in re.finditer(r'([a-zA-Z0-9_@-]+)\s*\{([^{}]*?(?:pins\s*=|function\s*=)[^{}]*?)\}', txt, re.S):
    name, body = block.group(1), block.group(2)
    if any(k in (name + body).lower() for k in ('pwm', 'twi0', 'twi1', 'twi2', 'twi3', 'spi3', 'i2s', 'pb', 'pd', 'pe', 'pl')):
        if any(k in (name + body).lower() for k in ('pwm', 'twi', 'spi3', 'i2s')):
            pins = re.findall(r'pins\s*=\s*([^;]+);', body)
            func = re.findall(r'function\s*=\s*([^;]+);', body)
            print(f"{name}: pins={pins} func={func}")

print("\n=== I2S STATUS ===")
for block in re.finditer(r'(i2s[0-4]_(?:mach|plat)[^{]*)\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}', txt, re.S):
    name, body = block.group(1).strip(), block.group(2)
    st = re.findall(r'status\s*=\s*"([^"]+)"', body)
    pctl = re.findall(r'pinctrl-0\s*=\s*<([^>]+)>', body)
    print(f"{name}: status={st} pinctrl-0={pctl}")
PY
