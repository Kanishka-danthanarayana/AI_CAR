#!/usr/bin/env bash
set -u

echo "=== ALL A733 OVERLAYS ==="
ls -1 /boot/dtb/allwinner/overlay/*a733* 2>/dev/null || true
ls -1 /boot/dtb/allwinner/overlay/*i2s* /boot/dtb/allwinner/overlay/*audio* /boot/dtb/allwinner/overlay/*sound* /boot/dtb/allwinner/overlay/*codec* 2>/dev/null || true

echo ""
echo "=== README OVERLAYS ==="
head -n 80 /boot/dtb/allwinner/overlay/README* 2>/dev/null || true

echo ""
echo "=== DTBO PINS (dtc if available) ==="
if command -v dtc >/dev/null 2>&1; then
  for f in /boot/dtb/allwinner/overlay/sun60i-a733-pwm*.dtbo /boot/dtb/allwinner/overlay/sun60i-a733-spwm*.dtbo /boot/dtb/allwinner/overlay/sun60i-a733-i2c*.dtbo /boot/dtb/allwinner/overlay/sun60i-a733-spi3*.dtbo; do
    [ -e "$f" ] || continue
    echo "--- $(basename "$f") ---"
    dtc -I dtb -O dts "$f" 2>/dev/null | grep -E "target|compatible|status|pins|function|pinctrl|pwm|spi|i2c" | head -n 30
  done
else
  echo "dtc not installed"
fi

echo ""
echo "=== DEVICE TREE SOUND / I2S / PWM / SPI / I2C ==="
ls -d /proc/device-tree/soc*/*i2s* /proc/device-tree/soc*/*sound* /proc/device-tree/soc*/*pwm* /proc/device-tree/soc*/*spi* /proc/device-tree/soc*/*twi* /proc/device-tree/*sound* 2>/dev/null || true

echo ""
echo "=== PINCTRL FUNCTIONS (if root/debugfs) ==="
sudo cat /sys/kernel/debug/pinctrl/*/pinmux-functions 2>/dev/null | grep -iE "pwm|i2s|twi|i2c|spi" | head -n 60 || true
