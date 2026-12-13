#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="/boot/orangepiEnv.txt"
USER_OVERLAY_DIR="/boot/overlay-user"

echo "[1/6] Installing system packages..."
sudo apt-get update
sudo apt-get install -y \
  python3-pip \
  python3-venv \
  python3-opencv \
  python3-numpy \
  python3-pil \
  python3-smbus \
  python3-spidev \
  python3-libgpiod \
  i2c-tools \
  alsa-utils \
  mpv \
  device-tree-compiler \
  espeak-ng \
  v4l-utils

echo "[2/6] Compiling custom I2S0 generic audio overlay (INMP441 + MAX98357A)..."
sudo mkdir -p "${USER_OVERLAY_DIR}"
sudo dtc -@ -I dts -O dtb \
  -o "${USER_OVERLAY_DIR}/i2s0-generic.dtbo" \
  "${SCRIPT_DIR}/sun60i-a733-i2s0-generic.dts"

echo "[3/6] Configuring /boot/orangepiEnv.txt..."
if [ ! -f "${ENV_FILE}.bak" ]; then
  sudo cp "${ENV_FILE}" "${ENV_FILE}.bak"
fi

sudo python3 - << 'PY'
from pathlib import Path

env_path = Path("/boot/orangepiEnv.txt")
lines = env_path.read_text().splitlines()

desired_overlays = "i2c0 spi3-cs0-cs1-spidev pwm1 pwm2 pwm3 pwm4 uart7"
desired_user_overlays = "i2s0-generic"

new_lines = []
has_overlays = False
has_user_overlays = False

for line in lines:
    if line.startswith("overlays="):
        new_lines.append(f"overlays={desired_overlays}")
        has_overlays = True
    elif line.startswith("user_overlays="):
        new_lines.append(f"user_overlays={desired_user_overlays}")
        has_user_overlays = True
    else:
        new_lines.append(line)

if not has_overlays:
    new_lines.append(f"overlays={desired_overlays}")
if not has_user_overlays:
    new_lines.append(f"user_overlays={desired_user_overlays}")

env_path.write_text("\n".join(new_lines) + "\n")
print("Updated /boot/orangepiEnv.txt:")
print(env_path.read_text())
PY

echo "[4/6] Adding udev rule for non-root PWM, GPIO, and SPI access..."
sudo tee /etc/udev/rules.d/99-car-hardware.rules >/dev/null << 'UDEV'
SUBSYSTEM=="pwm*", ACTION=="add", PROGRAM="/bin/sh -c 'chown -R root:gpio /sys%p && chmod -R 770 /sys%p'"
SUBSYSTEM=="pwm*", ACTION=="change", PROGRAM="/bin/sh -c 'chown -R root:gpio /sys%p && chmod -R 770 /sys%p'"
KERNEL=="gpiochip*", GROUP="gpio", MODE="0660"
SUBSYSTEM=="spidev", GROUP="spi", MODE="0660"
UDEV

# The udev rules above assign these groups, so they must exist or udev silently keeps root:root
for grp in gpio spi; do
  sudo groupadd -f "${grp}"
done
for grp in gpio i2c spi video audio dialout; do
  sudo usermod -aG "${grp}" "${USER}" || true
done

echo "[5/6] Ensuring spidev and i2c-dev kernel modules load on boot..."
if ! grep -qx "spidev" /etc/modules 2>/dev/null; then
  echo "spidev" | sudo tee -a /etc/modules >/dev/null
fi
if ! grep -qx "i2c-dev" /etc/modules 2>/dev/null; then
  echo "i2c-dev" | sudo tee -a /etc/modules >/dev/null
fi

echo "[6/6] Creating Python virtual environment and installing requirements..."
PROJECT_DIR="$(dirname "${SCRIPT_DIR}")"
if [ ! -d "${PROJECT_DIR}/.venv" ]; then
  python3 -m venv --system-site-packages "${PROJECT_DIR}/.venv"
fi
"${PROJECT_DIR}/.venv/bin/pip" install --upgrade pip
"${PROJECT_DIR}/.venv/bin/pip" install -r "${PROJECT_DIR}/requirements.txt"

echo "Setup complete! A reboot is required for device tree overlays to take effect."
