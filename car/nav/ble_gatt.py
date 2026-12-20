"""BlueZ Bluetooth LE GATT server advertising as 'Bee-Car' for 1-tap phone control & homing."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from typing import Any, Callable, Optional

from car.nav.homing import _parse_hcitool_rssi

BEE_SERVICE_UUID = "7b3e0001-b3e0-4c6a-9a11-7b3e00010000"
BEE_CMD_CHAR_UUID = "7b3e0002-b3e0-4c6a-9a11-7b3e00010000"
BEE_STATUS_CHAR_UUID = "7b3e0003-b3e0-4c6a-9a11-7b3e00010000"

try:
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib
    _HAS_BLUEZ = True
except ImportError:
    dbus = None  # type: ignore[assignment]
    GLib = None  # type: ignore[assignment]
    _HAS_BLUEZ = False


def parse_ble_command(raw: bytes) -> Optional[tuple[str, dict[str, Any]]]:
    """Decode a compact JSON command written to BEE_CMD_CHAR_UUID."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    action = str(data.pop("a", None) or data.pop("action", None) or "").strip().lower()
    if not action:
        return None
    return action, data


def pack_ble_status(status: dict[str, Any]) -> bytes:
    """Encode a compact <= 180-byte JSON telemetry snapshot for BLE GATT read/notify."""
    hm = status.get("homing") or {}
    tgt = hm.get("target") or {}
    lt = status.get("lights") or {}
    bat = status.get("battery") or {}
    rssi = hm.get("rssi_dbm") if hm.get("rssi_dbm") is not None else tgt.get("rssi_dbm")
    chat = status.get("chat_log") or []
    reply = ""
    for msg in reversed(chat):
        if msg.get("role") == "assistant":
            reply = str(msg.get("text") or "")
            break
    payload = {
        "m": str(status.get("mode") or "idle"),
        "r": str(status.get("reason") or "")[:28],
        "s": round(float(rssi), 1) if rssi is not None else None,
        "b": bat.get("percent"),
        "hl": str(lt.get("headlights") or "auto"),
        "hz": 1 if lt.get("hazard") else 0,
        "ug": 1 if lt.get("underglow") == "on" else 0,
        "hs": str(hm.get("stage") or "IDLE"),
        "reply": reply[:72],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(raw) > 180:
        cur_r = str(payload["reply"])
        payload["reply"] = cur_r[: max(0, len(cur_r) - (len(raw) - 175))]
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return raw


class BeeBleGattServer:
    """Advertises 'Bee-Car' over BLE GATT so a phone connects directly with zero Wi-Fi setup."""

    def __init__(
        self,
        command_handler: Callable[[str, dict[str, Any]], dict[str, Any]],
        status_provider: Callable[[], dict[str, Any]],
        on_phone_connected: Optional[Callable[[str, str], None]] = None,
        on_rssi: Optional[Callable[[str, str, int], None]] = None,
        local_name: str = "Bee-Car",
        adapter_path: str = "/org/bluez/hci0",
    ) -> None:
        self._command_handler = command_handler
        self._status_provider = status_provider
        self._on_phone_connected = on_phone_connected
        self._on_rssi = on_rssi
        self.local_name = local_name
        self.adapter_path = adapter_path
        self.active = False
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[object] = None
        self._bound_connected: set[str] = set()

    @property
    def available(self) -> bool:
        return _HAS_BLUEZ

    def start(self) -> bool:
        if not _HAS_BLUEZ or self._running:
            return False
        self._running = True
        self._thread = threading.Thread(target=self._run, name="ble-gatt", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        loop = self._loop
        if loop is not None and _HAS_BLUEZ:
            try:
                loop.quit()  # type: ignore[attr-defined]
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.active = False

    def _poll_connected_phones(self, bus: Any, om: Any) -> None:
        try:
            objs = om.GetManagedObjects()
        except Exception:
            return
        seen_now: set[str] = set()
        for path, ifaces in objs.items():
            dev = ifaces.get("org.bluez.Device1")
            if not dev or not bool(dev.get("Connected", False)):
                continue
            mac = str(dev.get("Address") or "").strip().upper()
            if not mac or mac == "00:00:00:00:00:00":
                continue
            name = str(dev.get("Name") or dev.get("Alias") or "Phone").strip()
            seen_now.add(mac)
            if mac not in self._bound_connected:
                self._bound_connected.add(mac)
                if not bool(dev.get("Trusted", False)):
                    try:
                        props = dbus.Interface(bus.get_object("org.bluez", path), "org.freedesktop.DBus.Properties")
                        props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
                    except Exception:
                        pass
                if self._on_phone_connected is not None:
                    try:
                        self._on_phone_connected(mac, name)
                    except Exception:
                        pass
            if self._on_rssi is not None:
                rssi: Optional[int] = int(dev["RSSI"]) if "RSSI" in dev else None
                if rssi is None and shutil.which("hcitool"):
                    try:
                        res = subprocess.run(["hcitool", "rssi", mac], capture_output=True, text=True, timeout=1.0)
                        if res.returncode == 0:
                            rssi = _parse_hcitool_rssi(res.stdout)
                    except Exception:
                        pass
                if rssi is not None:
                    try:
                        self._on_rssi(mac, name, rssi)
                    except Exception:
                        pass
        self._bound_connected.intersection_update(seen_now)

    def _run(self) -> None:
        if not _HAS_BLUEZ:
            return
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        bus = dbus.SystemBus()
        loop = GLib.MainLoop()
        self._loop = loop
        server = self

        def _ensure_discoverable(props_obj: Any) -> None:
            for key, val in (
                ("Powered", dbus.Boolean(True)),
                ("Alias", dbus.String(self.local_name)),
                ("DiscoverableTimeout", dbus.UInt32(0)),
                ("PairableTimeout", dbus.UInt32(0)),
                ("Pairable", dbus.Boolean(True)),
                ("Discoverable", dbus.Boolean(True)),
            ):
                try:
                    props_obj.Set("org.bluez.Adapter1", key, val)
                except Exception:
                    pass

        adapter_props: Any = None
        try:
            adapter_props = dbus.Interface(bus.get_object("org.bluez", self.adapter_path), "org.freedesktop.DBus.Properties")
            _ensure_discoverable(adapter_props)
        except Exception:
            adapter_props = None

        class _InvalidArgs(dbus.exceptions.DBusException):
            _dbus_error_name = "org.freedesktop.DBus.Error.InvalidArgs"

        class _BeeAdvertisement(dbus.service.Object):
            PATH = "/org/bee/advertisement0"

            def __init__(self, b: Any) -> None:
                super().__init__(b, self.PATH)

            def _props(self) -> dict[str, Any]:
                return {
                    "Type": "peripheral",
                    "ServiceUUIDs": dbus.Array([BEE_SERVICE_UUID], signature="s"),
                    "LocalName": dbus.String(server.local_name),
                    "Discoverable": dbus.Boolean(True),
                }

            @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}")
            def GetAll(self, iface: str) -> dict[str, Any]:
                if iface != "org.bluez.LEAdvertisement1":
                    raise _InvalidArgs()
                return self._props()

            @dbus.service.method("org.bluez.LEAdvertisement1", in_signature="", out_signature="")
            def Release(self) -> None:
                pass

        class _BeeStatusChar(dbus.service.Object):
            PATH = "/org/bee/service0/char1"

            def __init__(self, b: Any, service_path: str) -> None:
                self.service_path = service_path
                self.notifying = False
                super().__init__(b, self.PATH)

            def get_properties(self) -> dict[str, Any]:
                return {
                    "org.bluez.GattCharacteristic1": {
                        "Service": dbus.ObjectPath(self.service_path),
                        "UUID": BEE_STATUS_CHAR_UUID,
                        "Flags": dbus.Array(["read", "notify"], signature="s"),
                    }
                }

            def push_notify(self) -> None:
                if not self.notifying:
                    return
                raw = pack_ble_status(server._status_provider())
                val = dbus.Array([dbus.Byte(x) for x in raw], signature="y")
                self.PropertiesChanged("org.bluez.GattCharacteristic1", {"Value": val}, [])

            @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}")
            def GetAll(self, iface: str) -> dict[str, Any]:
                if iface != "org.bluez.GattCharacteristic1":
                    raise _InvalidArgs()
                return self.get_properties()[iface]

            @dbus.service.method("org.bluez.GattCharacteristic1", in_signature="a{sv}", out_signature="ay")
            def ReadValue(self, _options: dict[str, Any]) -> Any:
                raw = pack_ble_status(server._status_provider())
                return dbus.Array([dbus.Byte(x) for x in raw], signature="y")

            @dbus.service.method("org.bluez.GattCharacteristic1", in_signature="", out_signature="")
            def StartNotify(self) -> None:
                self.notifying = True
                self.push_notify()

            @dbus.service.method("org.bluez.GattCharacteristic1", in_signature="", out_signature="")
            def StopNotify(self) -> None:
                self.notifying = False

            @dbus.service.signal("org.freedesktop.DBus.Properties", signature="sa{sv}as")
            def PropertiesChanged(self, iface: str, changed: dict[str, Any], invalidated: list[str]) -> None:
                pass

        class _BeeCmdChar(dbus.service.Object):
            PATH = "/org/bee/service0/char0"

            def __init__(self, b: Any, service_path: str, status_char: _BeeStatusChar) -> None:
                self.service_path = service_path
                self._status_char = status_char
                super().__init__(b, self.PATH)

            def get_properties(self) -> dict[str, Any]:
                return {
                    "org.bluez.GattCharacteristic1": {
                        "Service": dbus.ObjectPath(self.service_path),
                        "UUID": BEE_CMD_CHAR_UUID,
                        "Flags": dbus.Array(["write", "write-without-response"], signature="s"),
                    }
                }

            @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}")
            def GetAll(self, iface: str) -> dict[str, Any]:
                if iface != "org.bluez.GattCharacteristic1":
                    raise _InvalidArgs()
                return self.get_properties()[iface]

            @dbus.service.method("org.bluez.GattCharacteristic1", in_signature="aya{sv}", out_signature="")
            def WriteValue(self, value: Any, _options: dict[str, Any]) -> None:
                parsed = parse_ble_command(bytes(int(x) & 0xFF for x in value))
                if parsed is None:
                    return
                act, data = parsed
                try:
                    server._command_handler(act, data)
                except Exception as exc:
                    print(f"[WARN] BLE command {act!r} failed: {exc}")
                GLib.timeout_add(150, lambda: (self._status_char.push_notify(), False)[1])

        class _BeeService(dbus.service.Object):
            PATH = "/org/bee/service0"

            def __init__(self, b: Any) -> None:
                super().__init__(b, self.PATH)

            def get_properties(self) -> dict[str, Any]:
                return {
                    "org.bluez.GattService1": {
                        "UUID": BEE_SERVICE_UUID,
                        "Primary": True,
                    }
                }

            @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}")
            def GetAll(self, iface: str) -> dict[str, Any]:
                if iface != "org.bluez.GattService1":
                    raise _InvalidArgs()
                return self.get_properties()[iface]

        class _BeeApp(dbus.service.Object):
            PATH = "/org/bee/app"

            def __init__(self, b: Any, svc: _BeeService, chs: list[Any]) -> None:
                self._objs = [svc, *chs]
                super().__init__(b, self.PATH)

            @dbus.service.method("org.freedesktop.DBus.ObjectManager", in_signature="", out_signature="a{oa{sa{sv}}}")
            def GetManagedObjects(self) -> dict[str, Any]:
                return {obj.PATH: obj.get_properties() for obj in self._objs}

        svc = _BeeService(bus)
        st_char = _BeeStatusChar(bus, svc.PATH)
        cmd_char = _BeeCmdChar(bus, svc.PATH, st_char)
        app = _BeeApp(bus, svc, [cmd_char, st_char])
        adv = _BeeAdvertisement(bus)

        gatt_mgr = dbus.Interface(bus.get_object("org.bluez", self.adapter_path), "org.bluez.GattManager1")
        ad_mgr = dbus.Interface(bus.get_object("org.bluez", self.adapter_path), "org.bluez.LEAdvertisingManager1")
        om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")

        def _on_app_ok() -> None:
            server.active = True
            print(f"BLE GATT server active and advertising as '{server.local_name}'.", flush=True)

        def _on_app_err(exc: Any) -> None:
            print(f"[WARN] BLE GATT RegisterApplication failed: {exc}", flush=True)

        def _on_adv_ok() -> None:
            pass

        def _on_adv_err(exc: Any) -> None:
            print(f"[WARN] BLE LEAdvertising failed: {exc}", flush=True)

        gatt_mgr.RegisterApplication(app.PATH, {}, reply_handler=_on_app_ok, error_handler=_on_app_err)
        ad_mgr.RegisterAdvertisement(adv.PATH, {}, reply_handler=_on_adv_ok, error_handler=_on_adv_err)

        tick_count = 0

        def _tick() -> bool:
            nonlocal tick_count
            if not server._running:
                return False
            tick_count += 1
            if adapter_props is not None and tick_count % 33 == 0:
                try:
                    if not bool(adapter_props.Get("org.bluez.Adapter1", "Discoverable")):
                        _ensure_discoverable(adapter_props)
                except Exception:
                    pass
            server._poll_connected_phones(bus, om)
            st_char.push_notify()
            return True

        GLib.timeout_add(900, _tick)
        try:
            loop.run()
        finally:
            server.active = False
            try:
                ad_mgr.UnregisterAdvertisement(adv.PATH)
            except Exception:
                pass
            try:
                gatt_mgr.UnregisterApplication(app.PATH)
            except Exception:
                pass
