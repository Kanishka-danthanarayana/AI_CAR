#!/bin/bash
# Installs the car control agent as a systemd service that starts at power-on.
# Usage: sudo bash ~/car_app/pi_agent/install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Please run with sudo: sudo bash $0"
    exit 1
fi

AGENT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(dirname "$AGENT_DIR")"
CAR_USER="${SUDO_USER:-orangepi}"
TOKEN_FILE="$APP_DIR/config/agent_token"

if [ ! -s "$TOKEN_FILE" ]; then
    python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > "$TOKEN_FILE"
fi
chown "$CAR_USER:$CAR_USER" "$TOKEN_FILE"
chmod 600 "$TOKEN_FILE"

sed -e "s|@AGENT_DIR@|$AGENT_DIR|g" -e "s|@CAR_USER@|$CAR_USER|g" \
    "$AGENT_DIR/car-agent.service" > /etc/systemd/system/car-agent.service

systemctl daemon-reload
systemctl enable car-agent.service
systemctl restart car-agent.service

# Lets Windows find the Pi as <hostname>.local when discovery broadcasts are blocked.
if systemctl list-unit-files avahi-daemon.service >/dev/null 2>&1; then
    systemctl enable --now avahi-daemon.service >/dev/null 2>&1 || true
fi

sleep 2
systemctl --no-pager --lines=5 status car-agent.service || true
echo
echo "Car agent installed. It now starts automatically at every power-on."
