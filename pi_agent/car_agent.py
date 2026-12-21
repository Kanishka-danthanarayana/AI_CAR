#!/usr/bin/env python3
"""Car control agent: Wi-Fi management and car app launcher for the desktop app.

Runs as root under systemd (NetworkManager changes need root). The car app
itself is started as the unprivileged car user. Standard library only, so it
runs on the system Python before the car's venv is involved.

HTTP API (port 8765, every request needs the X-Car-Token header):
    GET  /status              Pi, Wi-Fi and car app state
    GET  /wifi/scan           Visible Wi-Fi networks
    POST /wifi/connect        {"ssid": str, "password": str | null}  (null = saved password, "" = open network)
    POST /car/start           {"mode": str}
    POST /car/stop
    POST /pi/shutdown         Stop car app and power off the Orange Pi
    GET  /wiring              HTML wiring diagram
    GET  /repo/info           Current Git commit & tracked file list on Pi
    GET  /repo/archive        ZIP archive of tracked repository files at HEAD
    GET  /car/log             Last lines of the car app log

UDP discovery (port 8766): a datagram starting with CAR_AGENT_DISCOVER gets a
JSON reply. The agent also broadcasts the same JSON to port 8767 every few
seconds.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

APP_DIR = Path(__file__).resolve().parent.parent
TOKEN_FILE = APP_DIR / "config" / "agent_token"
OTA_TOKEN_FILE = APP_DIR / "config" / "ota_token"
LOG_DIR = Path("/tmp/bee_logs")
CAR_LOG = LOG_DIR / "car_app.log"
VENV_PY = APP_DIR / ".venv" / "bin" / "python"
CAR_USER = os.environ.get("CAR_USER", "orangepi")

HTTP_PORT = 8765
DISCOVERY_PORT = 8766
BEACON_PORT = 8767
CAR_WEB_PORT = 8080
WIFI_IF = "wlan0"
AP_IF = "ap0"
AP_SSID = "Bee-Car-WiFi"
AP_PASS = "beecar1234"
AP_IP = "10.42.0.1"
AP_CIDR = "10.42.0.1/24"
AP_RUN_DIR = Path("/run/bee_ap")
CAR_MODES = ("idle", "manual", "autonomous", "follow", "come_to_me", "gps_follow", "face-demo")
DISCOVERY_MAGIC = b"CAR_AGENT_DISCOVER"
MAX_BODY = 16 * 1024
MAX_LOG_BYTES = 5 * 1024 * 1024

_UUID_RE = re.compile(r"\(([0-9a-f-]{36})\)")
_CH_RE = re.compile(r"\bchannel\s+(\d+)\b")
_STATION_RE = re.compile(r"^Station\s+([0-9A-Fa-f:]{17})", re.MULTILINE)


def _find_bin(name: str, *fallbacks: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    for path in fallbacks:
        if Path(path).exists():
            return path
    return None


_IW_BIN = _find_bin("iw", "/usr/sbin/iw", "/sbin/iw")
_HOSTAPD_BIN = _find_bin("hostapd", "/usr/sbin/hostapd", "/sbin/hostapd")
_DNSMASQ_BIN = _find_bin("dnsmasq", "/usr/sbin/dnsmasq", "/sbin/dnsmasq")


def log(msg: str) -> None:
    print(f"[car-agent] {msg}", flush=True)


def load_token() -> str:
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text().strip()
        if token:
            return token
    token = secrets.token_urlsafe(24)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token + "\n")
    os.chmod(TOKEN_FILE, 0o600)
    try:
        pw = pwd.getpwnam(CAR_USER)
        os.chown(TOKEN_FILE, pw.pw_uid, pw.pw_gid)
    except (KeyError, PermissionError):
        pass
    return token


# --------------------------------------------------------------------------- #
# NetworkManager
# --------------------------------------------------------------------------- #

def _nmcli(*args: str, timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)


def _split_terse(line: str) -> list[str]:
    """Split one line of `nmcli -t` output; ':' and '\\' inside values are backslash-escaped."""
    fields: list[str] = []
    cur: list[str] = []
    esc = False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            fields.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    fields.append("".join(cur))
    return fields


def _unescape_value(text: str) -> str:
    return ":".join(_split_terse(text.strip()))


def saved_wifi_profiles() -> list[dict[str, str]]:
    out = _nmcli("-t", "-f", "NAME,UUID,TYPE", "connection", "show")
    profiles = []
    for line in out.stdout.splitlines():
        f = _split_terse(line)
        if len(f) < 3 or f[2] != "802-11-wireless":
            continue
        ssid = _nmcli("-g", "802-11-wireless.ssid", "connection", "show", "uuid", f[1])
        profiles.append({"name": f[0], "uuid": f[1], "ssid": _unescape_value(ssid.stdout)})
    return profiles


def active_wifi_uuid() -> Optional[str]:
    out = _nmcli("-t", "-f", "UUID,TYPE,DEVICE", "connection", "show", "--active")
    for line in out.stdout.splitlines():
        f = _split_terse(line)
        if len(f) >= 3 and f[1] == "802-11-wireless" and f[2] == WIFI_IF:
            return f[0]
    return None


def wifi_status() -> dict[str, Any]:
    """Read wlan0 status quickly via `iw` + `ip` (~2 ms); fallback to `nmcli` if `iw` missing."""
    status: dict[str, Any] = {"connected": False, "ssid": None, "signal": None,
                              "frequency_mhz": None, "connection": None, "ip": None}
    if _IW_BIN:
        try:
            lnk = subprocess.run([_IW_BIN, "dev", WIFI_IF, "link"], capture_output=True, text=True, timeout=1.5)
            out = lnk.stdout or ""
            if lnk.returncode == 0 and "Connected to" in out:
                status["connected"] = True
                m_ssid = re.search(r"SSID:\s*(.+)", out)
                m_sig = re.search(r"signal:\s*(-?\d+)\s*dBm", out)
                m_freq = re.search(r"freq:\s*(\d+)", out)
                if m_ssid:
                    status["ssid"] = m_ssid.group(1).strip()
                    status["connection"] = status["ssid"]
                if m_sig:
                    dbm = int(m_sig.group(1))
                    status["signal"] = max(0, min(100, (dbm + 100) * 2))
                if m_freq:
                    status["frequency_mhz"] = int(m_freq.group(1))
                ip_res = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", WIFI_IF], capture_output=True, text=True, timeout=1.5)
                m_ip = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)", ip_res.stdout or "")
                if m_ip:
                    status["ip"] = m_ip.group(1)
            return status
        except Exception:
            pass
    dev = _nmcli("-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS", "device", "show", WIFI_IF)
    for line in dev.stdout.splitlines():
        f = _split_terse(line)
        key, val = f[0], ":".join(f[1:])
        if key == "GENERAL.STATE":
            status["connected"] = val.startswith("100")
        elif key == "GENERAL.CONNECTION" and val:
            status["connection"] = val
        elif key.startswith("IP4.ADDRESS") and status["ip"] is None and val:
            status["ip"] = val.split("/")[0]
    if status["connected"]:
        for net in _scan_list(rescan=False):
            if net["in_use"]:
                status.update(ssid=net["ssid"], signal=net["signal"], frequency_mhz=net["frequency_mhz"])
                break
    return status


def _scan_list(rescan: bool) -> list[dict[str, Any]]:
    args = ["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY,FREQ", "device", "wifi", "list", "ifname", WIFI_IF]
    out = _nmcli(*args, "--rescan", "yes" if rescan else "no", timeout=30)
    if rescan and out.returncode != 0:
        out = _nmcli(*args, "--rescan", "auto", timeout=30)
    best: dict[str, dict[str, Any]] = {}
    for line in out.stdout.splitlines():
        f = _split_terse(line)
        if len(f) < 5 or not f[1]:
            continue
        try:
            signal_pct = int(f[2])
        except ValueError:
            signal_pct = 0
        try:
            freq = int(f[4].split()[0])
        except (ValueError, IndexError):
            freq = None
        net = {"ssid": f[1], "signal": signal_pct, "security": f[3] if f[3] != "--" else "",
               "frequency_mhz": freq, "in_use": f[0].strip() == "*"}
        prev = best.get(net["ssid"])
        if prev is None or net["in_use"] or (not prev["in_use"] and net["signal"] > prev["signal"]):
            best[net["ssid"]] = net
    return sorted(best.values(), key=lambda n: (not n["in_use"], -n["signal"]))


def wifi_scan() -> list[dict[str, Any]]:
    saved = {p["ssid"] for p in saved_wifi_profiles()}
    nets = _scan_list(rescan=True)
    for n in nets:
        n["saved"] = n["ssid"] in saved
    return nets


def _security_args(security: str, password: Optional[str]) -> list[str]:
    sec = (security or "").upper()
    if not password and not sec:
        return []
    if "802.1X" in sec:
        raise ValueError("Enterprise (802.1X) Wi-Fi is not supported")
    if not password:
        raise ValueError("This network needs a password")
    if "WEP" in sec:
        return ["wifi-sec.key-mgmt", "none", "wifi-sec.wep-key0", password]
    if "WPA3" in sec and "WPA2" not in sec and "WPA1" not in sec:
        return ["wifi-sec.key-mgmt", "sae", "wifi-sec.psk", password]
    return ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]


def _friendly_nm_error(stderr: str) -> str:
    text = stderr.strip() or "unknown error"
    if "Secrets were required" in text or "802-11-wireless-security.psk" in text:
        return "Wrong password"
    if "No network with SSID" in text or "not found" in text.lower():
        return "Network not found (out of range?)"
    if "Timeout" in text or "timed out" in text:
        return "Timed out while connecting"
    return text.replace("Error: ", "").splitlines()[-1][:200]


def _derive_ap_mac() -> Optional[str]:
    """Derive a locally-administered MAC for ap0 that won't collide with wlan0 or p2p."""
    try:
        raw = Path(f"/sys/class/net/{WIFI_IF}/address").read_text().strip()
        parts = [int(x, 16) for x in raw.split(":")]
        if len(parts) != 6:
            return None
        parts[0] = (parts[0] | 0x02) & 0xFE  # locally administered, unicast
        parts[5] = parts[5] ^ 0x02
        return ":".join(f"{b:02x}" for b in parts)
    except Exception:
        return None


def _detect_24g_channel() -> int:
    """Return wlan0's 2.4 GHz channel if connected on 2.4 GHz; otherwise channel 6."""
    if not _IW_BIN:
        return 6
    try:
        out = subprocess.run([_IW_BIN, "dev", WIFI_IF, "info"], capture_output=True, text=True, timeout=3.0)
        m = _CH_RE.search(out.stdout or "")
        if m:
            ch = int(m.group(1))
            if 1 <= ch <= 13:
                return ch
    except Exception:
        pass
    return 6


def _kill_stale_ap_procs() -> None:
    """Terminate leftover hostapd/dnsmasq instances referencing AP_RUN_DIR."""
    marker = str(AP_RUN_DIR).encode()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if marker in cmd and (b"hostapd" in cmd or b"dnsmasq" in cmd):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    time.sleep(0.3)


def _ap_has_ip() -> bool:
    try:
        out = subprocess.run(["ip", "-4", "addr", "show", "dev", AP_IF], capture_output=True, text=True, timeout=3.0)
        return AP_IP in (out.stdout or "")
    except Exception:
        return False


def _ap_client_count() -> int:
    if not _IW_BIN:
        return 0
    try:
        out = subprocess.run([_IW_BIN, "dev", AP_IF, "station", "dump"], capture_output=True, text=True, timeout=1.0)
        return len(_STATION_RE.findall(out.stdout or ""))
    except Exception:
        return 0


class CarApManager:
    """Maintains the car's own always-on WPA2 hotspot (ap0 @ 10.42.0.1) alongside wlan0.

    No IP forwarding / NAT is enabled so Android keeps 4G/5G mobile data alive when
    bound to Bee-Car-WiFi via WifiNetworkSpecifier.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._hostapd: Optional[subprocess.Popen[bytes]] = None
        self._dnsmasq: Optional[subprocess.Popen[bytes]] = None
        self._channel: int = 6
        self._last_error: str = ""
        self._watchdog: Optional[threading.Thread] = None

    def start(self) -> None:
        self._bring_up()
        if self._watchdog is None:
            self._watchdog = threading.Thread(target=self._watchdog_loop, name="ap-watchdog", daemon=True)
            self._watchdog.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._stop_procs()

    def _stop_procs(self) -> None:
        for name in ("_dnsmasq", "_hostapd"):
            proc = getattr(self, name)
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.5)
                except Exception:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                setattr(self, name, None)

    def _write_hostapd_conf(self, channel: int, use_11n: bool = True) -> Path:
        conf = AP_RUN_DIR / "hostapd.conf"
        lines = [
            f"interface={AP_IF}",
            "driver=nl80211",
            f"ssid={AP_SSID}",
            "hw_mode=g",
            f"channel={channel}",
        ]
        if use_11n:
            lines.append("ieee80211n=1")
        lines += [
            "wmm_enabled=1",
            "auth_algs=1",
            "wpa=2",
            f"wpa_passphrase={AP_PASS}",
            "wpa_key_mgmt=WPA-PSK",
            "rsn_pairwise=CCMP",
            "ignore_broadcast_ssid=0",
            "",
        ]
        conf.write_text("\n".join(lines), encoding="utf-8")
        return conf

    def _launch_hostapd(self, channel: int, use_11n: bool) -> bool:
        assert _HOSTAPD_BIN is not None
        conf = self._write_hostapd_conf(channel, use_11n=use_11n)
        log_path = AP_RUN_DIR / "hostapd.log"
        logf = open(log_path, "wb")
        try:
            proc = subprocess.Popen(
                [_HOSTAPD_BIN, str(conf)],
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
            )
        finally:
            logf.close()
        time.sleep(1.2)
        if proc.poll() is not None:
            tail = ""
            try:
                tail = " | ".join(log_path.read_text(errors="replace").splitlines()[-3:])
            except OSError:
                pass
            self._last_error = f"hostapd exited ({proc.returncode}): {tail}"[:260]
            log(self._last_error)
            return False
        self._hostapd = proc
        self._channel = channel
        return True

    def _bring_up(self) -> bool:
        if not (_IW_BIN and _HOSTAPD_BIN and _DNSMASQ_BIN):
            self._last_error = "Missing iw/hostapd/dnsmasq binary"
            log(self._last_error)
            return False
        with self._lock:
            self._stop_procs()
            _kill_stale_ap_procs()
            try:
                AP_RUN_DIR.mkdir(parents=True, exist_ok=True)
                if not Path(f"/sys/class/net/{AP_IF}").exists():
                    add = subprocess.run(
                        [_IW_BIN, "dev", WIFI_IF, "interface", "add", AP_IF, "type", "__ap"],
                        capture_output=True, text=True, timeout=8.0,
                    )
                    if add.returncode != 0:
                        self._last_error = f"iw add {AP_IF} failed: {(add.stderr or add.stdout).strip()}"[:240]
                        log(self._last_error)
                        return False
                # Keep NetworkManager away from ap0 before & after configuring IP.
                subprocess.run(["nmcli", "device", "set", AP_IF, "managed", "no"], capture_output=True, timeout=5.0)
                subprocess.run(["ip", "link", "set", "dev", AP_IF, "down"], capture_output=True, timeout=5.0)
                ap_mac = _derive_ap_mac()
                if ap_mac:
                    subprocess.run(["ip", "link", "set", "dev", AP_IF, "address", ap_mac], capture_output=True, timeout=5.0)
                subprocess.run(["ip", "addr", "flush", "dev", AP_IF], capture_output=True, timeout=5.0)
                add_ip = subprocess.run(
                    ["ip", "addr", "add", AP_CIDR, "dev", AP_IF],
                    capture_output=True, text=True, timeout=5.0,
                )
                if add_ip.returncode != 0 and "File exists" not in (add_ip.stderr or ""):
                    self._last_error = f"ip addr add failed: {(add_ip.stderr or add_ip.stdout).strip()}"[:240]
                    log(self._last_error)
                    return False
                subprocess.run(["ip", "link", "set", "dev", AP_IF, "up"], capture_output=True, timeout=5.0)
                subprocess.run(["nmcli", "device", "set", AP_IF, "managed", "no"], capture_output=True, timeout=5.0)

                ch = _detect_24g_channel()
                ok = self._launch_hostapd(ch, use_11n=True)
                if not ok:
                    ok = self._launch_hostapd(6, use_11n=False)
                if not ok:
                    return False

                dlog_path = AP_RUN_DIR / "dnsmasq.log"
                dlog = open(dlog_path, "wb")
                try:
                    self._dnsmasq = subprocess.Popen(
                        [
                            _DNSMASQ_BIN,
                            "--no-daemon",
                            "--port=0",
                            f"--interface={AP_IF}",
                            "--except-interface=lo",
                            "--bind-interfaces",
                            "--dhcp-range=10.42.0.20,10.42.0.120,255.255.255.0,12h",
                            f"--dhcp-option=option:router,{AP_IP}",
                            "--dhcp-option=6",
                            "--no-resolv",
                            "--no-hosts",
                            f"--pid-file={AP_RUN_DIR / 'dnsmasq.pid'}",
                            f"--dhcp-leasefile={AP_RUN_DIR / 'dnsmasq.leases'}",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=dlog,
                        stderr=subprocess.STDOUT,
                    )
                finally:
                    dlog.close()
                time.sleep(0.4)
                if self._dnsmasq.poll() is not None:
                    tail = ""
                    try:
                        tail = " | ".join(dlog_path.read_text(errors="replace").splitlines()[-3:])
                    except OSError:
                        pass
                    self._last_error = f"dnsmasq exited ({self._dnsmasq.returncode}): {tail}"[:240]
                    log(self._last_error)
                    return False
                self._last_error = ""
                log(f"car AP ready: ssid={AP_SSID} ip={AP_IP} ch={self._channel}")
                return True
            except Exception as exc:
                self._last_error = str(exc)[:240]
                log(f"car AP start error: {self._last_error}")
                return False

    def _is_healthy_locked(self) -> bool:
        return (
            Path(f"/sys/class/net/{AP_IF}").exists()
            and self._hostapd is not None and self._hostapd.poll() is None
            and self._dnsmasq is not None and self._dnsmasq.poll() is None
            and _ap_has_ip()
        )

    def ensure_healthy(self) -> None:
        with self._lock:
            healthy = self._is_healthy_locked()
            want_ch = _detect_24g_channel()
            stale_ch = (want_ch != self._channel and 1 <= want_ch <= 13 and healthy is False)
        if not healthy or stale_ch:
            log(f"recovering car AP ({AP_SSID} @ {AP_IP})...")
            self._bring_up()

    def _watchdog_loop(self) -> None:
        while not self._stop.wait(10.0):
            self.ensure_healthy()

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = self._is_healthy_locked()
            ch = self._channel
            err = self._last_error
        return {
            "active": active,
            "ssid": AP_SSID,
            "ip": AP_IP,
            "channel": ch,
            "clients": _ap_client_count() if active else 0,
            "last_error": err,
        }


class WifiManager:
    def __init__(self, ap: Optional[CarApManager] = None) -> None:
        self._ap = ap
        self._lock = threading.Lock()
        self._busy = False
        self.last_result: dict[str, Any] = {"state": "idle", "ssid": None, "message": "", "time": 0.0}
        self._status_cache: tuple[float, dict[str, Any]] = (0.0, {})

    def status(self) -> dict[str, Any]:
        ts, cached = self._status_cache
        if time.monotonic() - ts > 10.0 or not cached:
            cached = wifi_status()
            self._status_cache = (time.monotonic(), cached)
        return cached

    def _set_result(self, state: str, ssid: str, message: str) -> None:
        self.last_result = {"state": state, "ssid": ssid, "message": message, "time": time.time()}
        self._status_cache = (0.0, {})
        log(f"wifi {state}: {ssid} {message}")

    def disconnect(self) -> None:
        with self._lock:
            if self._busy:
                raise RuntimeError("Already switching Wi-Fi, please wait")
            self._busy = True
        try:
            _nmcli("device", "disconnect", WIFI_IF, timeout=15)
            self._set_result("disconnected", "", "Disconnected")
        finally:
            with self._lock:
                self._busy = False
            if self._ap is not None:
                threading.Thread(target=self._ap.ensure_healthy, daemon=True).start()

    def connect(self, ssid: str, password: Optional[str]) -> None:
        with self._lock:
            if self._busy:
                raise RuntimeError("Already switching Wi-Fi, please wait")
            self._busy = True
        self._set_result("connecting", ssid, "")
        threading.Thread(target=self._connect_worker, args=(ssid, password), daemon=True).start()

    def _connect_worker(self, ssid: str, password: Optional[str]) -> None:
        # Let the HTTP reply leave before the link may drop.
        time.sleep(1.0)
        created: Optional[str] = None
        try:
            prev = active_wifi_uuid()
            profiles = [p for p in saved_wifi_profiles() if p["ssid"] == ssid]
            if password is None:
                if not profiles:
                    raise ValueError("No saved password for this network")
                target = profiles[0]["uuid"]
            else:
                security = next((n["security"] for n in _scan_list(rescan=False) if n["ssid"] == ssid), "WPA2")
                sec_args = _security_args(security, password)
                added = _nmcli("connection", "add", "type", "wifi", "ifname", WIFI_IF,
                               "con-name", ssid, "ssid", ssid, *sec_args,
                               "connection.autoconnect", "yes")
                m = _UUID_RE.search(added.stdout)
                if added.returncode != 0 or not m:
                    raise ValueError(_friendly_nm_error(added.stderr or added.stdout))
                created = target = m.group(1)

            up = _nmcli("--wait", "45", "connection", "up", "uuid", target, "ifname", WIFI_IF, timeout=60)
            if up.returncode == 0:
                if created:
                    for p in profiles:
                        _nmcli("connection", "delete", "uuid", p["uuid"])
                # Lock Pi exclusively to the selected Wi-Fi profile.
                _nmcli("connection", "modify", "uuid", target, "connection.autoconnect", "yes")
                for p in saved_wifi_profiles():
                    if p["uuid"] != target:
                        _nmcli("connection", "modify", "uuid", p["uuid"], "connection.autoconnect", "no")
                self._set_result("connected", ssid, "Connected")
                return

            error = _friendly_nm_error(up.stderr)
            if created:
                _nmcli("connection", "delete", "uuid", created)
            if prev and prev != target:
                _nmcli("--wait", "30", "connection", "up", "uuid", prev, timeout=40)
            self._set_result("failed", ssid, error)
        except (ValueError, subprocess.TimeoutExpired, OSError) as exc:
            if created:
                _nmcli("connection", "delete", "uuid", created)
            self._set_result("failed", ssid, str(exc) or exc.__class__.__name__)
        finally:
            with self._lock:
                self._busy = False
            if self._ap is not None:
                self._ap.ensure_healthy()


# --------------------------------------------------------------------------- #
# Car app process
# --------------------------------------------------------------------------- #

def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _find_car_pids() -> list[int]:
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"car.brain" in cmd and any(c.endswith(b"python") or b"python3" in c for c in cmd[:1]):
            pids.append(int(entry.name))
    return pids


def _pid_mode(pid: int) -> Optional[str]:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return None
    if "--mode" in cmd:
        i = cmd.index("--mode")
        if i + 1 < len(cmd):
            return cmd[i + 1]
    return "idle"


def _tail(path: Path, lines: int) -> str:
    if not path.exists():
        return ""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 64 * 1024))
        data = f.read().decode(errors="replace")
    return "\n".join(data.splitlines()[-lines:])


class CarProcess:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._mode: Optional[str] = None
        self._started: float = 0.0
        self.last_exit: Optional[int] = None

    def _reap(self) -> None:
        if self._proc is not None and self._proc.poll() is not None:
            self.last_exit = self._proc.returncode
            log(f"car app exited with code {self.last_exit}")
            self._proc = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._reap()
            managed = self._proc is not None
            pids = _find_car_pids()
            mode = self._mode if managed else (_pid_mode(pids[0]) if pids else None)
            running = managed or bool(pids)
            return {
                "running": running,
                "mode": mode if running else None,
                "uptime_s": round(time.monotonic() - self._started) if managed else None,
                "web_ready": running and _port_open(CAR_WEB_PORT),
                "web_port": CAR_WEB_PORT,
                "started_outside_app": running and not managed,
                "last_exit": self.last_exit,
            }

    def start(self, mode: str) -> None:
        if mode not in CAR_MODES:
            raise ValueError(f"Unknown mode {mode!r}")
        with self._lock:
            self._reap()
            if self._proc is not None and self._mode == mode:
                return
        self.stop()
        with self._lock:
            pw = pwd.getpwnam(CAR_USER)
            groups = os.getgrouplist(CAR_USER, pw.pw_gid)
            env = {
                "HOME": pw.pw_dir, "USER": CAR_USER, "LOGNAME": CAR_USER,
                "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1",
            }
            runtime_dir = Path(f"/run/user/{pw.pw_uid}")
            if runtime_dir.exists():
                env["XDG_RUNTIME_DIR"] = str(runtime_dir)
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            os.chown(LOG_DIR, pw.pw_uid, pw.pw_gid)
            if CAR_LOG.exists() and CAR_LOG.stat().st_size > MAX_LOG_BYTES:
                CAR_LOG.replace(CAR_LOG.with_suffix(".log.1"))
            logf = open(CAR_LOG, "ab")
            os.chown(CAR_LOG, pw.pw_uid, pw.pw_gid)
            logf.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start mode={mode} =====\n".encode())
            logf.flush()
            try:
                self._proc = subprocess.Popen(
                    [str(VENV_PY), "-m", "car.brain", "--mode", mode],
                    cwd=str(APP_DIR), env=env,
                    user=pw.pw_uid, group=pw.pw_gid, extra_groups=groups,
                    stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            finally:
                logf.close()
            self._mode = mode
            self._started = time.monotonic()
            self.last_exit = None
            log(f"car app started (pid {self._proc.pid}, mode {mode})")

    def stop(self) -> None:
        with self._lock:
            pids = set(_find_car_pids())
            if self._proc is not None:
                pids.add(self._proc.pid)
            for sig, wait_s in ((signal.SIGINT, 10.0), (signal.SIGTERM, 5.0), (signal.SIGKILL, 2.0)):
                alive = [p for p in pids if _pid_alive(p)]
                if not alive:
                    break
                for p in alive:
                    try:
                        if sig == signal.SIGKILL and os.getpgid(p) == p:
                            os.killpg(p, sig)
                        else:
                            os.kill(p, sig)
                    except (ProcessLookupError, PermissionError):
                        pass
                deadline = time.monotonic() + wait_s
                while time.monotonic() < deadline and any(_pid_alive(p) for p in alive):
                    if self._proc is not None:
                        self._proc.poll()
                    time.sleep(0.2)
            if self._proc is not None:
                self._proc.poll()
                self._proc = None
                log("car app stopped")


def _pid_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[-1].split()[0] != "Z"


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #

def _local_ip_towards(addr: str) -> Optional[str]:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((addr, 9))
            return s.getsockname()[0]
    except OSError:
        return None


def _broadcast_addrs() -> list[tuple[str, str]]:
    """(local_ip, broadcast_ip) for every IPv4 address with a broadcast address."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show"], capture_output=True, text=True, timeout=5)
        data = json.loads(out.stdout or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    result = []
    for iface in data:
        for a in iface.get("addr_info", []):
            if a.get("broadcast") and a.get("local"):
                result.append((a["local"], a["broadcast"]))
    return result


class Discovery:
    def __init__(self, wifi: WifiManager) -> None:
        self.wifi = wifi
        self._stop = threading.Event()

    def _payload(self, ip: Optional[str]) -> bytes:
        st = self.wifi.status()
        return json.dumps({
            "app": "car-agent", "hostname": socket.gethostname(), "ip": ip,
            "port": HTTP_PORT, "ssid": st.get("ssid"),
        }).encode()

    def start(self) -> None:
        threading.Thread(target=self._responder, daemon=True).start()
        threading.Thread(target=self._beacon, daemon=True).start()

    def _responder(self) -> None:
        while not self._stop.is_set():
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind(("", DISCOVERY_PORT))
                    while not self._stop.is_set():
                        data, addr = s.recvfrom(1024)
                        if data.startswith(DISCOVERY_MAGIC):
                            s.sendto(self._payload(_local_ip_towards(addr[0])), addr)
            except OSError as exc:
                log(f"discovery responder error: {exc}")
                time.sleep(2)

    def _beacon(self) -> None:
        while not self._stop.wait(6.0):
            for local_ip, bcast in _broadcast_addrs():
                if local_ip.startswith("127."):
                    continue
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                        s.bind((local_ip, 0))
                        s.sendto(self._payload(local_ip), (bcast, BEACON_PORT))
                except OSError:
                    pass


def _shutdown_pi_worker(car: CarProcess) -> None:
    # Let the HTTP response flush back before tearing down Wi-Fi / OS
    time.sleep(0.4)
    try:
        car.stop()
    except Exception as exc:
        log(f"stop before shutdown failed: {exc}")
    try:
        subprocess.run(["sync"], timeout=5, check=False)
    except Exception:
        pass
    for cmd in (["systemctl", "poweroff"], ["shutdown", "-h", "now"]):
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            continue
    log("poweroff command failed")


# --------------------------------------------------------------------------- #
# Cloud OTA Updater (with automatic rollback on failed compile / health check)
# --------------------------------------------------------------------------- #

def _scrub_secret(text: str, secret: str) -> str:
    if not text or not secret:
        return text or ""
    return text.replace(secret, "***")


def _build_github_auth_url(origin_url: str, token: str) -> str:
    url = (origin_url or "").strip()
    tok = (token or "").strip()
    if tok and url.startswith("https://github.com/"):
        return "https://x-access-token:" + tok + "@github.com/" + url[len("https://github.com/"):]
    return url


def _file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


class OtaManager:
    """Pulls updates from origin/main over Home Wi-Fi with automatic rollback."""

    def __init__(self, car: CarProcess, wifi: WifiManager) -> None:
        self._car = car
        self._wifi = wifi
        self._lock = threading.Lock()
        self._busy = False
        self.last_status: dict[str, Any] = {
            "state": "idle",
            "current": self.current_short_head(),
            "remote": "",
            "behind": 0,
            "rolled_back": False,
            "message": "",
            "time": 0.0,
        }

    def _load_ota_token(self) -> str:
        if OTA_TOKEN_FILE.exists():
            try:
                return OTA_TOKEN_FILE.read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return ""

    def _run_git_user(self, *args: str, timeout: float = 35.0) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": timeout,
            "env": env,
        }
        try:
            pw = pwd.getpwnam(CAR_USER)
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                kwargs["user"] = pw.pw_uid
                kwargs["group"] = pw.pw_gid
                env["HOME"] = pw.pw_dir
                env["USER"] = CAR_USER
        except (KeyError, AttributeError):
            pass
        return subprocess.run(_git_args(*args), **kwargs)

    def current_head(self) -> str:
        try:
            res = self._run_git_user("rev-parse", "HEAD", timeout=5.0)
            return res.stdout.strip() if res.returncode == 0 else ""
        except Exception:
            return ""

    def current_short_head(self) -> str:
        head = self.current_head()
        return head[:7] if head else ""

    def _auth_remote_url(self, token: str) -> str:
        res = self._run_git_user("remote", "get-url", "origin", timeout=5.0)
        if res.returncode != 0:
            raise ValueError("Git origin remote is not configured.")
        return _build_github_auth_url(res.stdout.strip(), token)

    def _friendly_fetch_error(self, raw_err: str, token: str) -> str:
        clean = _scrub_secret(raw_err, token).strip()
        low = clean.lower()
        if any(k in low for k in ("authentication failed", "could not read username", "repository not found", "403", "401")):
            return "Private repo: add a read-only GitHub token to config/ota_token (or make the repo public)."
        return (clean.splitlines()[-1] if clean else "Failed to fetch update from GitHub.")[:200]

    def _set_status(
        self,
        state: str,
        message: str,
        *,
        current: Optional[str] = None,
        remote: Optional[str] = None,
        behind: Optional[int] = None,
        rolled_back: bool = False,
    ) -> None:
        cur = current if current is not None else self.last_status.get("current", "")
        rem = remote if remote is not None else self.last_status.get("remote", "")
        beh = behind if behind is not None else self.last_status.get("behind", 0)
        self.last_status = {
            "state": state,
            "current": cur,
            "remote": rem,
            "behind": beh,
            "rolled_back": rolled_back,
            "message": message,
            "time": time.time(),
        }
        log(f"ota {state}: {message}")

    def status(self) -> dict[str, Any]:
        st = dict(self.last_status)
        if not st.get("current"):
            st["current"] = self.current_short_head()
        return st

    def check(self) -> dict[str, Any]:
        cur_short = self.current_short_head()
        if not self._wifi.status().get("connected"):
            return {"ok": False, "error": "Connect the car to Home Wi-Fi first.", "current": cur_short}
        token = self._load_ota_token()
        try:
            url = self._auth_remote_url(token)
            fetch = self._run_git_user("fetch", "--prune", url, "main", timeout=30.0)
            if fetch.returncode != 0:
                msg = self._friendly_fetch_error(fetch.stderr or fetch.stdout, token)
                return {"ok": False, "error": msg, "current": cur_short}
            rem_res = self._run_git_user("rev-parse", "--short", "FETCH_HEAD", timeout=5.0)
            rem_short = rem_res.stdout.strip() if rem_res.returncode == 0 else ""
            cnt_res = self._run_git_user("rev-list", "--count", "HEAD..FETCH_HEAD", timeout=5.0)
            behind = int(cnt_res.stdout.strip()) if cnt_res.returncode == 0 and cnt_res.stdout.strip().isdigit() else 0
            return {
                "ok": True,
                "current": cur_short,
                "remote": rem_short,
                "behind": behind,
                "up_to_date": behind == 0,
            }
        except Exception as exc:
            return {"ok": False, "error": _scrub_secret(str(exc), token)[:200], "current": cur_short}

    def start_update(self) -> None:
        with self._lock:
            if self._busy:
                raise RuntimeError("Update already in progress")
            self._busy = True
        self._set_status("checking", "Checking GitHub for updates...", current=self.current_short_head())
        threading.Thread(target=self._update_worker, name="ota-worker", daemon=True).start()

    def _wait_car_healthy(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{CAR_WEB_PORT}/api/status", timeout=2.0) as r:
                    if r.status == 200:
                        return True
            except Exception:
                time.sleep(1.0)
        return False

    def _rollback(self, prev_head: str, prev_short: str, prev_mode: str, reason: str) -> None:
        self._set_status("rolling_back", f"{reason} Rolling back to {prev_short}...", current=prev_short, rolled_back=True)
        self._run_git_user("reset", "--hard", prev_head, timeout=20.0)
        try:
            self._car.start(prev_mode)
            self._wait_car_healthy(20.0)
        except Exception as exc:
            log(f"rollback restart warning: {exc}")
        self._set_status(
            "failed",
            f"Update failed health check; rolled back to {prev_short}.",
            current=prev_short,
            rolled_back=True,
        )

    def _update_worker(self) -> None:
        token = self._load_ota_token()
        try:
            if not self._wifi.status().get("connected"):
                self._set_status("failed", "Connect the car to Home Wi-Fi first.", current=self.current_short_head())
                return

            prev_head = self.current_head()
            prev_short = prev_head[:7] if prev_head else ""
            prev_mode = self._car.status().get("mode") or "idle"
            agent_file = APP_DIR / "pi_agent" / "car_agent.py"
            prev_agent_sha = _file_sha256(agent_file)

            url = self._auth_remote_url(token)
            self._set_status("downloading", "Downloading latest code from GitHub...", current=prev_short)
            fetch = self._run_git_user("fetch", "--prune", url, "main", timeout=45.0)
            if fetch.returncode != 0:
                msg = self._friendly_fetch_error(fetch.stderr or fetch.stdout, token)
                self._set_status("failed", msg, current=prev_short)
                return

            rem_res = self._run_git_user("rev-parse", "FETCH_HEAD", timeout=5.0)
            fetch_head = rem_res.stdout.strip() if rem_res.returncode == 0 else ""
            rem_short = fetch_head[:7] if fetch_head else ""
            if not fetch_head:
                self._set_status("failed", "Could not read fetched commit.", current=prev_short)
                return
            if fetch_head == prev_head:
                self._set_status("up_to_date", f"Already up to date ({prev_short}).", current=prev_short, remote=rem_short, behind=0)
                return

            merge = self._run_git_user("merge", "--ff-only", "FETCH_HEAD", timeout=25.0)
            if merge.returncode != 0:
                detail = _scrub_secret((merge.stderr or merge.stdout).strip(), token).splitlines()[-1] if (merge.stderr or merge.stdout) else "merge conflict"
                self._set_status("failed", f"Could not apply update: {detail[:160]}", current=prev_short, remote=rem_short)
                return

            compile_res = subprocess.run(
                [str(VENV_PY), "-m", "py_compile", "car/brain.py", "pi_agent/car_agent.py"],
                cwd=str(APP_DIR),
                capture_output=True,
                text=True,
                timeout=30.0,
            )
            if compile_res.returncode != 0:
                self._rollback(prev_head, prev_short, prev_mode, "Syntax check failed.")
                return

            self._set_status("restarting", f"Restarting Bee with {rem_short}...", current=rem_short, remote=rem_short)
            self._car.stop()
            self._car.start(prev_mode)
            if not self._wait_car_healthy(35.0):
                self._rollback(prev_head, prev_short, prev_mode, "Car app did not come back online.")
                return

            new_agent_sha = _file_sha256(agent_file)
            self._set_status("done", f"Updated to {rem_short}!", current=rem_short, remote=rem_short, behind=0)
            if new_agent_sha and new_agent_sha != prev_agent_sha:
                def _restart_self() -> None:
                    time.sleep(2.0)
                    os.kill(os.getpid(), signal.SIGTERM)
                threading.Thread(target=_restart_self, daemon=True).start()
        except Exception as exc:
            self._set_status("failed", _scrub_secret(str(exc), token)[:200], current=self.current_short_head())
        finally:
            with self._lock:
                self._busy = False


def _git_args(*args: str) -> list[str]:
    return ["git", "-c", f"safe.directory={APP_DIR}", "-C", str(APP_DIR), *args]


def _repo_info() -> dict[str, Any]:
    """Return current Pi Git HEAD and tracked file list for client auto-sync."""
    head = subprocess.check_output(_git_args("rev-parse", "HEAD"), text=True, timeout=5).strip()
    raw = subprocess.check_output(_git_args("ls-tree", "-r", "-z", "--name-only", "HEAD"), timeout=5)
    files = [p.decode("utf-8") for p in raw.split(b"\x00") if p]
    return {"head": head, "short": head[:7], "files": files}


def _repo_archive() -> bytes:
    """Build a ZIP archive of tracked repository files at HEAD (excludes models, logs, tokens)."""
    return subprocess.check_output(_git_args("archive", "--format=zip", "HEAD"), timeout=20)


# --------------------------------------------------------------------------- #
# HTTP API
# --------------------------------------------------------------------------- #

def make_handler(
    token: str,
    wifi: WifiManager,
    car: CarProcess,
    ap: Optional[CarApManager] = None,
    ota: Optional[OtaManager] = None,
):
    class Handler(BaseHTTPRequestHandler):
        server_version = "CarAgent/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if secrets.compare_digest(self.headers.get("X-Car-Token", ""), token):
                return True
            self._send({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return False

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError("Request too large")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            return data

        def _status(self) -> dict[str, Any]:
            return {
                "hostname": socket.gethostname(),
                "wifi": wifi.status(),
                "ap": ap.status() if ap is not None else {"active": False, "ssid": AP_SSID, "ip": AP_IP, "channel": 6, "clients": 0, "last_error": ""},
                "wifi_last_result": wifi.last_result,
                "car": car.status(),
                "ota": ota.status() if ota is not None else {"state": "idle"},
                "time": time.time(),
            }

        def do_GET(self) -> None:
            if not self._authorized():
                return
            path = self.path.split("?")[0]
            try:
                if path == "/status":
                    self._send(self._status())
                elif path == "/wifi/scan":
                    self._send({"networks": wifi_scan()})
                elif path == "/car/log":
                    self._send({"log": _tail(CAR_LOG, 80)})
                elif path == "/ota/status":
                    self._send(ota.status() if ota is not None else {"state": "idle"})
                elif path == "/wiring":
                    w_file = APP_DIR / "docs" / "wiring_diagram.html"
                    if w_file.exists():
                        self._send({"html": w_file.read_text(encoding="utf-8")})
                    else:
                        self._send({"error": "Wiring diagram not found"}, HTTPStatus.NOT_FOUND)
                elif path == "/repo/info":
                    self._send(_repo_info())
                elif path == "/repo/archive":
                    archive = _repo_archive()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(len(archive)))
                    self.end_headers()
                    self.wfile.write(archive)
                else:
                    self._send({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:  # noqa: BLE001 - report to the client instead of dropping the socket
                self._send({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:
            if not self._authorized():
                return
            path = self.path.split("?")[0]
            try:
                body = self._body()
                if path == "/wifi/connect":
                    ssid = body.get("ssid")
                    password = body.get("password")
                    if not isinstance(ssid, str) or not ssid or len(ssid) > 32:
                        raise ValueError("Invalid network name")
                    if password is not None and (not isinstance(password, str) or len(password) > 63):
                        raise ValueError("Invalid password")
                    wifi.connect(ssid, password)
                    self._send({"ok": True}, HTTPStatus.ACCEPTED)
                elif path == "/wifi/disconnect":
                    wifi.disconnect()
                    self._send({"ok": True, "wifi": wifi.status()})
                elif path == "/car/start":
                    car.start(str(body.get("mode", "idle")))
                    self._send({"ok": True, "car": car.status()})
                elif path == "/car/stop":
                    car.stop()
                    self._send({"ok": True, "car": car.status()})
                elif path == "/pi/shutdown":
                    log("poweroff requested via agent API")
                    threading.Thread(target=_shutdown_pi_worker, args=(car,), daemon=True).start()
                    self._send({"ok": True, "status": "shutting_down"}, HTTPStatus.ACCEPTED)
                elif path == "/ota/check":
                    if ota is None:
                        raise RuntimeError("OTA manager unavailable")
                    self._send(ota.check())
                elif path == "/ota/update":
                    if ota is None:
                        raise RuntimeError("OTA manager unavailable")
                    ota.start_update()
                    self._send({"ok": True, "ota": ota.status()}, HTTPStatus.ACCEPTED)
                else:
                    self._send({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except (ValueError, KeyError) as exc:
                self._send({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except RuntimeError as exc:
                self._send({"error": str(exc)}, HTTPStatus.CONFLICT)
            except Exception as exc:  # noqa: BLE001
                self._send({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def main() -> None:
    token = load_token()
    ap = CarApManager()
    ap.start()
    wifi = WifiManager(ap=ap)
    car = CarProcess()
    ota = OtaManager(car=car, wifi=wifi)
    Discovery(wifi).start()
    server = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), make_handler(token, wifi, car, ap, ota))
    server.daemon_threads = True

    def _shutdown(_signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    def _autostart_car() -> None:
        time.sleep(2.0)
        try:
            if not car.status()["running"]:
                log("auto-starting car app (mode=idle) so Bee-Car-WiFi & web app are ready on boot")
                car.start("idle")
        except Exception as exc:
            log(f"auto-start failed: {exc}")

    threading.Thread(target=_autostart_car, daemon=True).start()
    log(f"listening on :{HTTP_PORT} (discovery udp :{DISCOVERY_PORT}, ap={AP_SSID} @ {AP_IP})")
    try:
        server.serve_forever()
    finally:
        ap.stop()


if __name__ == "__main__":
    main()
