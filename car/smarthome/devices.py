"""Wi-Fi Smart Home controller (Tasmota/ESP8266/ESP32 HTTP & Home Assistant REST)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

import requests


class SmartHomeController:
    """Manages named Wi-Fi lights, fans, and plugs defined in config/smarthome.json."""

    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path)
        self._devices: list[dict[str, Any]] = []
        self._states: dict[str, bool] = {}
        self._session = requests.Session()
        self.reload()

    def reload(self) -> None:
        if not self.config_path.exists():
            self._devices = []
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            self._devices = list(data.get("devices", []))
        except Exception:
            self._devices = []

    def save_devices(self, devices: list[dict[str, Any]]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._devices = devices
        self.config_path.write_text(json.dumps({"devices": devices}, indent=2), encoding="utf-8")

    def list_devices(self) -> list[dict[str, Any]]:
        """Public device summary (served over HTTP), so URLs and tokens are deliberately omitted."""
        out = []
        for d in self._devices:
            name = str(d.get("name", ""))
            out.append({
                "name": name,
                "aliases": list(d.get("aliases", [])),
                "type": str(d.get("type", "http")),
                "state": self._states.get(name.lower()),
            })
        return out

    def find_device(self, text: str) -> Optional[dict[str, Any]]:
        low = text.lower()
        # Longest name match first so "bedroom light" beats "light"
        sorted_devs = sorted(self._devices, key=lambda d: len(str(d.get("name", ""))), reverse=True)
        for dev in sorted_devs:
            name = str(dev.get("name", "")).lower().strip()
            if name and name in low:
                return dev
            for alias in dev.get("aliases", []):
                al = str(alias).lower().strip()
                if al and al in low:
                    return dev
        # Word-overlap fallback (e.g. "living light" -> "living room light")
        words = set(re.findall(r"[a-z0-9]+", low))
        for dev in sorted_devs:
            dwords = set(re.findall(r"[a-z0-9]+", str(dev.get("name", "")).lower()))
            if dwords and dwords.issubset(words):
                return dev
        return None

    def set_power(self, device_name_or_text: str, turn_on: bool) -> tuple[bool, str]:
        dev = self.find_device(device_name_or_text)
        if dev is None:
            known = ", ".join(str(d.get("name", "")) for d in self._devices) or "none configured"
            return False, f"I couldn't find that Wi-Fi device. Configured devices: {known}."

        name = str(dev.get("name", "device"))
        kind = str(dev.get("type", "http")).lower()
        try:
            if kind == "home_assistant":
                base = str(dev["base_url"]).rstrip("/")
                entity = str(dev["entity_id"])
                domain = entity.split(".")[0] if "." in entity else "homeassistant"
                svc = "turn_on" if turn_on else "turn_off"
                headers = {"Authorization": f"Bearer {dev.get('token', '')}", "Content-Type": "application/json"}
                r = self._session.post(f"{base}/api/services/{domain}/{svc}", headers=headers, json={"entity_id": entity}, timeout=4)
                ok = r.ok
            else:
                url = str(dev["on_url"] if turn_on else dev["off_url"])
                method = str(dev.get("method", "GET")).upper()
                if method == "POST":
                    body = dev.get("on_body" if turn_on else "off_body")
                    r = self._session.post(url, json=body, timeout=4)
                else:
                    r = self._session.get(url, timeout=4)
                ok = r.ok
        except Exception as exc:
            return False, f"Wi-Fi request to {name} failed: {exc}"

        if ok:
            self._states[name.lower()] = turn_on
            return True, f"Turned {'on' if turn_on else 'off'} {name}."
        return False, f"{name} returned an error over Wi-Fi."
