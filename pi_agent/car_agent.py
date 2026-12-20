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

import json
import os
import pwd
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

APP_DIR = Path(__file__).resolve().parent.parent
TOKEN_FILE = APP_DIR / "config" / "agent_token"
LOG_DIR = APP_DIR / "logs"
CAR_LOG = LOG_DIR / "car_app.log"
VENV_PY = APP_DIR / ".venv" / "bin" / "python"
CAR_USER = os.environ.get("CAR_USER", "orangepi")

HTTP_PORT = 8765
DISCOVERY_PORT = 8766
BEACON_PORT = 8767
CAR_WEB_PORT = 8080
WIFI_IF = "wlan0"
CAR_MODES = ("idle", "manual", "autonomous", "follow", "come_to_me", "gps_follow", "face-demo")
DISCOVERY_MAGIC = b"CAR_AGENT_DISCOVER"
MAX_BODY = 16 * 1024
MAX_LOG_BYTES = 5 * 1024 * 1024

_UUID_RE = re.compile(r"\(([0-9a-f-]{36})\)")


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
    status: dict[str, Any] = {"connected": False, "ssid": None, "signal": None,
                              "frequency_mhz": None, "connection": None, "ip": None}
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


class WifiManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy = False
        self.last_result: dict[str, Any] = {"state": "idle", "ssid": None, "message": "", "time": 0.0}
        self._status_cache: tuple[float, dict[str, Any]] = (0.0, {})

    def status(self) -> dict[str, Any]:
        ts, cached = self._status_cache
        if time.monotonic() - ts > 2.0 or not cached:
            cached = wifi_status()
            self._status_cache = (time.monotonic(), cached)
        return cached

    def _set_result(self, state: str, ssid: str, message: str) -> None:
        self.last_result = {"state": state, "ssid": ssid, "message": message, "time": time.time()}
        self._status_cache = (0.0, {})
        log(f"wifi {state}: {ssid} {message}")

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
        while not self._stop.wait(3.0):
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
    # Let the HTTP response flush back to Car Control before tearing down Wi-Fi / OS
    time.sleep(0.4)
    try:
        car.stop()
    except Exception as exc:
        log(f"stop before shutdown failed: {exc}")
    for cmd in (["systemctl", "poweroff"], ["shutdown", "-h", "now"]):
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            continue
    log("poweroff command failed")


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

def make_handler(token: str, wifi: WifiManager, car: CarProcess):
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
                "wifi_last_result": wifi.last_result,
                "car": car.status(),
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
    wifi = WifiManager()
    car = CarProcess()
    Discovery(wifi).start()
    server = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), make_handler(token, wifi, car))
    server.daemon_threads = True

    def _shutdown(_signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    def _autostart_car() -> None:
        time.sleep(2.0)
        try:
            if not car.status()["running"]:
                log("auto-starting car app (mode=idle) so Bee-Car Bluetooth & web app are ready on boot")
                car.start("idle")
        except Exception as exc:
            log(f"auto-start failed: {exc}")

    threading.Thread(target=_autostart_car, daemon=True).start()
    log(f"listening on :{HTTP_PORT} (discovery udp :{DISCOVERY_PORT})")
    server.serve_forever()


if __name__ == "__main__":
    main()
