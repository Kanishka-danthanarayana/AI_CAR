#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/home/${USER}/car_app"

echo "[1/2] Installing avahi-daemon for orangepizero3w.local mDNS discovery..."
sudo apt-get update
sudo apt-get install -y avahi-daemon
sudo systemctl enable avahi-daemon
sudo systemctl restart avahi-daemon

echo "[2/2] Configuring autostart (car-agent manages Wi-Fi & car.brain on boot)..."
if systemctl list-unit-files car-agent.service >/dev/null 2>&1; then
    sudo systemctl enable car-agent.service
    sudo systemctl restart car-agent.service
    echo "car-agent.service is active. Use Car_Control.bat or Start_Car_And_Open_App.bat from any PC."
else
    sudo tee /etc/systemd/system/ai-car.service >/dev/null << SERVICE
[Unit]
Description=Orange Pi Zero 3W AI Autonomous Car Controller
After=network-online.target sound.target
Wants=network-online.target

[Service]
Type=simple
User=${USER}
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/.venv/bin/python -u -m car.brain --mode idle
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
SERVICE
    pkill -f 'car\.brain' 2>/dev/null || true
    sleep 1
    sudo systemctl daemon-reload
    sudo systemctl enable ai-car.service
    sudo systemctl restart ai-car.service
fi

echo ""
echo "Done! From ANY PC on the same Wi-Fi, open: https://orangepizero3w.local:8443/"
