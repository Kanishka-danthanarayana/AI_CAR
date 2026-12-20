"""BlueZ BLE GATT ('Bee-Car') + multiplexed Bluetooth RFCOMM HTTP tunnel server."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from typing import Any, Callable, Optional

from car.nav.homing import _parse_hcitool_rssi

BEE_SERVICE_UUID = "7b3e0001-b3e0-4c6a-9a11-7b3e00010000"
BEE_CMD_CHAR_UUID = "7b3e0002-b3e0-4c6a-9a11-7b3e00010000"
BEE_STATUS_CHAR_UUID = "7b3e0003-b3e0-4c6a-9a11-7b3e00010000"

# Unified full-speed HTTP-over-Bluetooth RFCOMM tunnel profile (SPP)
BEE_SPP_UUID = "7b3e0001-b3e0-4c6a-9a11-7b3e00010099"
BEE_SPP_CHANNEL = 22
BEE_DIRECT_RFCOMM_CHANNEL = 23

FRAME_HEADER = struct.Struct(">BII")  # (type: uint8, stream_id: uint32, length: uint32)
FRAME_OPEN = 1
FRAME_DATA = 2
FRAME_CLOSE = 3
FRAME_PING = 4
FRAME_PONG = 5
MAX_FRAME_LEN = 256 * 1024

_DEV_MAC_RE = re.compile(r"dev_([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})$")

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


def pack_frame(ftype: int, sid: int, data: bytes = b"") -> bytes:
    """Encode one binary multiplexer frame (9-byte big-endian header + payload)."""
    return FRAME_HEADER.pack(ftype & 0xFF, sid & 0xFFFFFFFF, len(data)) + data


def recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    """Read exactly `n` bytes from `sock`, returning None on EOF/error."""
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except BlockingIOError:
            time.sleep(0.005)
            continue
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _mac_from_bluez_path(path: str) -> str:
    m = _DEV_MAC_RE.search(path or "")
    return m.group(1).replace("_", ":").upper() if m else ""


class _RfcommMuxSession:
    """Multiplexes multiple local TCP streams (HTTP, MJPEG, audio, mic) over one RFCOMM socket."""

    def __init__(
        self,
        bt_sock: socket.socket,
        target_port: int = 8080,
        target_host: str = "127.0.0.1",
        on_close: Optional[Callable[[], None]] = None,
    ) -> None:
        self._bt = bt_sock
        try:
            self._bt.setblocking(True)
            self._bt.settimeout(None)
        except OSError:
            pass
        self._target_host = target_host
        self._target_port = int(target_port)
        self._on_close = on_close
        self._write_lock = threading.Lock()
        self._streams_lock = threading.Lock()
        self._streams: dict[int, socket.socket] = {}
        self._closed = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._read_loop, name="bt-rfcomm-mux", daemon=True)
        self._thread.start()

    def _send_frame(self, ftype: int, sid: int, data: bytes = b"") -> bool:
        pkt = pack_frame(ftype, sid, data)
        with self._write_lock:
            if self._closed:
                return False
            try:
                self._bt.sendall(pkt)
                return True
            except OSError:
                return False

    def _open_stream(self, sid: int) -> None:
        try:
            tcp = socket.create_connection((self._target_host, self._target_port), timeout=4.0)
            tcp.settimeout(None)
            try:
                tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        except OSError:
            self._send_frame(FRAME_CLOSE, sid)
            return
        with self._streams_lock:
            if self._closed:
                try:
                    tcp.close()
                except OSError:
                    pass
                return
            old = self._streams.pop(sid, None)
            self._streams[sid] = tcp
        if old is not None:
            try:
                old.close()
            except OSError:
                pass
        threading.Thread(target=self._pump_tcp_to_bt, args=(sid, tcp), name=f"bt-s-{sid}", daemon=True).start()

    def _pump_tcp_to_bt(self, sid: int, tcp: socket.socket) -> None:
        try:
            while not self._closed:
                try:
                    chunk = tcp.recv(8192)
                except OSError:
                    break
                if not chunk:
                    break
                if not self._send_frame(FRAME_DATA, sid, chunk):
                    break
        finally:
            self._close_stream(sid, notify_peer=True, expected=tcp)

    def _close_stream(self, sid: int, *, notify_peer: bool, expected: Optional[socket.socket] = None) -> None:
        with self._streams_lock:
            sock = self._streams.get(sid)
            if sock is not None and (expected is None or sock is expected):
                self._streams.pop(sid, None)
            else:
                sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if notify_peer and not self._closed:
            self._send_frame(FRAME_CLOSE, sid)

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                hdr = recv_exact(self._bt, FRAME_HEADER.size)
                if hdr is None:
                    break
                ftype, sid, length = FRAME_HEADER.unpack(hdr)
                if length > MAX_FRAME_LEN:
                    print(f"[BT] RFCOMM bad frame length={length}", flush=True)
                    break
                payload = recv_exact(self._bt, length) if length > 0 else b""
                if payload is None:
                    break
                if ftype == FRAME_OPEN:
                    # Open synchronously to 127.0.0.1 (<0.5 ms) so immediately following FRAME_DATA is never dropped
                    self._open_stream(sid)
                elif ftype == FRAME_DATA:
                    with self._streams_lock:
                        tcp = self._streams.get(sid)
                    if tcp is not None:
                        try:
                            tcp.sendall(payload)
                        except OSError:
                            self._close_stream(sid, notify_peer=True, expected=tcp)
                elif ftype == FRAME_CLOSE:
                    self._close_stream(sid, notify_peer=False)
                elif ftype == FRAME_PING:
                    self._send_frame(FRAME_PONG, 0)
        except Exception as exc:
            print(f"[BT] RFCOMM read loop error: {exc}", flush=True)
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._streams_lock:
            socks = list(self._streams.values())
            self._streams.clear()
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        try:
            self._bt.close()
        except OSError:
            pass
        if self._on_close is not None:
            try:
                self._on_close()
            except Exception:
                pass

    @property
    def active(self) -> bool:
        return not self._closed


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
        "reply": reply[:90],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(raw) > 180:
        cur_r = str(payload["reply"])
        payload["reply"] = cur_r[: max(0, len(cur_r) - (len(raw) - 175))]
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return raw


class BeeBleGattServer:
    """Advertises 'Bee-Car' over BLE GATT AND hosts the full RFCOMM HTTP tunnel (SPP)."""

    def __init__(
        self,
        command_handler: Callable[[str, dict[str, Any]], dict[str, Any]],
        status_provider: Callable[[], dict[str, Any]],
        on_phone_connected: Optional[Callable[[str, str], None]] = None,
        on_rssi: Optional[Callable[[str, str, int], None]] = None,
        local_name: str = "Bee-Car",
        adapter_path: str = "/org/bluez/hci0",
        http_port: int = 8080,
    ) -> None:
        self._command_handler = command_handler
        self._status_provider = status_provider
        self._on_phone_connected = on_phone_connected
        self._on_rssi = on_rssi
        self.local_name = local_name
        self.adapter_path = adapter_path
        self.http_port = int(http_port)
        self.adapter_mac: Optional[str] = None
        self.active = False
        self.spp_active = False
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[object] = None
        self._bound_connected: set[str] = set()
        self._spp_session: Optional[_RfcommMuxSession] = None
        self._direct_srv: Optional[socket.socket] = None
        self._direct_thread: Optional[threading.Thread] = None

    @property
    def available(self) -> bool:
        return _HAS_BLUEZ

    def start(self) -> bool:
        if not _HAS_BLUEZ or self._running:
            return False
        self._running = True
        self._thread = threading.Thread(target=self._run, name="ble-gatt", daemon=True)
        self._thread.start()
        if hasattr(socket, "AF_BLUETOOTH") and hasattr(socket, "BTPROTO_RFCOMM"):
            self._direct_thread = threading.Thread(
                target=self._direct_rfcomm_accept_loop, name="bt-direct-rfcomm", daemon=True
            )
            self._direct_thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        srv, self._direct_srv = self._direct_srv, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        sess, self._spp_session = self._spp_session, None
        if sess is not None:
            sess.close()
        loop = self._loop
        if loop is not None and _HAS_BLUEZ:
            try:
                loop.quit()  # type: ignore[attr-defined]
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._direct_thread is not None:
            self._direct_thread.join(timeout=2.0)
            self._direct_thread = None
        self.active = False
        self.spp_active = False

    def _start_mux_session(self, bt_sock: socket.socket, mac: str, label: str) -> None:
        try:
            bt_sock.setblocking(True)
            bt_sock.settimeout(None)
        except OSError:
            pass
        old = self._spp_session
        if old is not None:
            old.close()
        if mac and self._on_phone_connected is not None:
            try:
                self._on_phone_connected(mac, "Phone")
            except Exception:
                pass
        print(f"[BT] {label} tunnel connected: {mac}", flush=True)

        def _on_done() -> None:
            print(f"[BT] {label} tunnel closed: {mac}", flush=True)

        sess = _RfcommMuxSession(bt_sock, target_port=self.http_port, on_close=_on_done)
        self._spp_session = sess
        sess.start()

    def _direct_rfcomm_accept_loop(self) -> None:
        try:
            srv = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
            srv.bind((socket.BDADDR_ANY, BEE_DIRECT_RFCOMM_CHANNEL))
            srv.listen(2)
            srv.settimeout(1.0)
            self._direct_srv = srv
            print(f"[BT] Direct RFCOMM (ch {BEE_DIRECT_RFCOMM_CHANNEL}) listening.", flush=True)
        except OSError as exc:
            print(f"[WARN] Direct RFCOMM (ch {BEE_DIRECT_RFCOMM_CHANNEL}) bind failed: {exc}", flush=True)
            return
        try:
            while self._running:
                try:
                    bt_sock, peer = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                mac = str(peer[0]).strip().upper() if peer else ""
                self._start_mux_session(bt_sock, mac, f"Direct RFCOMM ch{BEE_DIRECT_RFCOMM_CHANNEL}")
        finally:
            self._direct_srv = None
            try:
                srv.close()
            except OSError:
                pass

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
            try:
                addr = str(adapter_props.Get("org.bluez.Adapter1", "Address") or "").strip().upper()
                if addr and addr != "00:00:00:00:00:00":
                    self.adapter_mac = addr
            except Exception:
                pass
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

        class _BeeSppProfile(dbus.service.Object):
            PATH = "/org/bee/spp_profile"

            def __init__(self, b: Any) -> None:
                super().__init__(b, self.PATH)

            @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
            def Release(self) -> None:
                server.spp_active = False

            @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
            def NewConnection(self, device_path: str, fd: Any, _props: dict[str, Any]) -> None:
                raw_fd = fd.take()
                try:
                    bt_sock = socket.fromfd(raw_fd, socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
                finally:
                    try:
                        os.close(raw_fd)
                    except OSError:
                        pass
                mac = _mac_from_bluez_path(str(device_path)) or str(device_path)
                server._start_mux_session(bt_sock, mac, "SPP RFCOMM")

            @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
            def RequestDisconnection(self, _device_path: str) -> None:
                sess, server._spp_session = server._spp_session, None
                if sess is not None:
                    sess.close()

        svc = _BeeService(bus)
        st_char = _BeeStatusChar(bus, svc.PATH)
        cmd_char = _BeeCmdChar(bus, svc.PATH, st_char)
        app = _BeeApp(bus, svc, [cmd_char, st_char])
        adv = _BeeAdvertisement(bus)
        spp = _BeeSppProfile(bus)

        gatt_mgr = dbus.Interface(bus.get_object("org.bluez", self.adapter_path), "org.bluez.GattManager1")
        ad_mgr = dbus.Interface(bus.get_object("org.bluez", self.adapter_path), "org.bluez.LEAdvertisingManager1")
        prof_mgr = dbus.Interface(bus.get_object("org.bluez", "/org/bluez"), "org.bluez.ProfileManager1")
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

        def _on_spp_ok() -> None:
            server.spp_active = True
            print(f"Bluetooth RFCOMM tunnel ready (ch {BEE_SPP_CHANNEL}, mac={server.adapter_mac}).", flush=True)

        def _on_spp_err(exc: Any) -> None:
            print(f"[WARN] Bluetooth RFCOMM RegisterProfile failed: {exc}", flush=True)

        gatt_mgr.RegisterApplication(app.PATH, {}, reply_handler=_on_app_ok, error_handler=_on_app_err)
        ad_mgr.RegisterAdvertisement(adv.PATH, {}, reply_handler=_on_adv_ok, error_handler=_on_adv_err)
        prof_mgr.RegisterProfile(
            spp.PATH,
            BEE_SPP_UUID,
            {
                "Name": "Bee-Car Tunnel",
                "Role": "server",
                "RequireAuthentication": dbus.Boolean(False),
                "RequireAuthorization": dbus.Boolean(False),
                "AutoConnect": dbus.Boolean(True),
                "Channel": dbus.UInt16(BEE_SPP_CHANNEL),
            },
            reply_handler=_on_spp_ok,
            error_handler=_on_spp_err,
        )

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
            server.spp_active = False
            sess, server._spp_session = server._spp_session, None
            if sess is not None:
                sess.close()
            try:
                prof_mgr.UnregisterProfile(spp.PATH)
            except Exception:
                pass
            try:
                ad_mgr.UnregisterAdvertisement(adv.PATH)
            except Exception:
                pass
            try:
                gatt_mgr.UnregisterApplication(app.PATH)
            except Exception:
                pass
