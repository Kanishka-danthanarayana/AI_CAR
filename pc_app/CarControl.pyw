"""Car Control - desktop app for the Orange Pi car.

Finds the Pi on the local network, shows which Wi-Fi it is on, lets you move it
to another Wi-Fi network, and starts/opens the car's web control page.
Talks to the car agent service on the Pi (car_app/pi_agent). Standard library
only: needs Python 3.8+ for Windows (python.org) and nothing else.
"""

from __future__ import annotations

import io
import json
import os
import queue
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
import webbrowser
import zipfile
from pathlib import Path
import tkinter.font as tkfont
from tkinter import ttk
from typing import Any, Callable, Optional

AGENT_TOKEN = "RMBLLkbORGFC_u_x_v4aEgl1MTiSak9R"
AGENT_PORT = 8765
DISCOVERY_PORT = 8766
BEACON_PORT = 8767
DISCOVERY_MAGIC = b"CAR_AGENT_DISCOVER"
FALLBACK_HOSTS = ("orangepizero3w.local",)
MODES = ("idle", "manual", "autonomous", "follow", "come_to_me", "gps_follow", "face-demo")
POLL_S = 3.0
WEB_READY_TIMEOUT_S = 120.0

SETTINGS_FILE = Path(os.environ.get("APPDATA", str(Path.home()))) / "CarControl" / "settings.json"

# LAN addresses must never go through a system/corporate proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class AgentError(Exception):
    pass


def load_settings() -> dict[str, Any]:
    try:
        return json.loads(SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_settings(settings: dict[str, Any]) -> None:
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(settings, indent=2))
    except OSError:
        pass


def agent_request(host: str, method: str, path: str, body: Optional[dict] = None,
                  timeout: float = 4.0) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://{host}:{AGENT_PORT}{path}", data=data, method=method,
        headers={"X-Car-Token": AGENT_TOKEN, "Content-Type": "application/json"},
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read()).get("error") or str(exc)
        except ValueError:
            msg = str(exc)
        if exc.code == 401:
            msg = "The Pi rejected this app's access key (token mismatch)."
        raise AgentError(msg) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise AgentError(f"Cannot reach the Pi at {host}: {getattr(exc, 'reason', exc)}") from None


def agent_raw(host: str, method: str, path: str, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(
        f"http://{host}:{AGENT_PORT}{path}", method=method,
        headers={"X-Car-Token": AGENT_TOKEN},
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise AgentError(f"HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise AgentError(f"Cannot reach the Pi at {host}: {getattr(exc, 'reason', exc)}") from None


def local_ipv4s() -> list[str]:
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith(("127.", "169.254.")))


def discover(timeout: float = 1.5) -> list[dict[str, Any]]:
    """Broadcast a discovery request on every local network and collect agent replies."""
    socks = []
    for ip in local_ipv4s() + ["0.0.0.0"]:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((ip, 0))
            targets = {"255.255.255.255"}
            if ip != "0.0.0.0":
                targets.add(ip.rsplit(".", 1)[0] + ".255")
            for t in targets:
                try:
                    s.sendto(DISCOVERY_MAGIC, (t, DISCOVERY_PORT))
                except OSError:
                    pass
            socks.append(s)
        except OSError:
            continue
    found: dict[str, dict[str, Any]] = {}
    deadline = time.monotonic() + timeout
    try:
        while socks and time.monotonic() < deadline:
            ready, _, _ = select.select(socks, [], [], max(0.0, deadline - time.monotonic()))
            for s in ready:
                try:
                    data, addr = s.recvfrom(2048)
                    info = json.loads(data)
                except (OSError, ValueError):
                    continue
                if isinstance(info, dict) and info.get("app") == "car-agent":
                    info["ip"] = addr[0]
                    found[addr[0]] = info
    finally:
        for s in socks:
            s.close()
    return list(found.values())


class BeaconListener:
    """Picks up the Pi's periodic broadcast, in case our discovery request is filtered."""

    def __init__(self) -> None:
        self.seen: dict[str, float] = {}
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", BEACON_PORT))
        except OSError:
            return
        while True:
            try:
                data, addr = s.recvfrom(2048)
                info = json.loads(data)
                if isinstance(info, dict) and info.get("app") == "car-agent":
                    self.seen[addr[0]] = time.monotonic()
            except (OSError, ValueError):
                time.sleep(1)

    def recent(self, max_age: float = 10.0) -> list[str]:
        now = time.monotonic()
        return [ip for ip, ts in list(self.seen.items()) if now - ts < max_age]


# --------------------------------------------------------------------------- #
# Look and feel
# --------------------------------------------------------------------------- #

BG = "#0e1014"
CARD = "#161a21"
CARD_HOVER = "#1d222b"
FIELD = "#0b0d11"
BORDER = "#262c37"
TEXT = "#eef1f6"
MUTED = "#8a93a6"
FAINT = "#5c6476"
ACCENT = "#4c8dff"
ACCENT_HOVER = "#6ba1ff"
GOOD = "#22c55e"
BAD = "#ef4444"
WARN = "#f5a524"
FONT = "Segoe UI"
MONO = "Consolas"

MODE_LABELS = {
    "idle": "Idle", "manual": "Manual", "autonomous": "Autonomous",
    "follow": "Follow", "come_to_me": "Come to me", "gps_follow": "GPS follow", "face-demo": "Face demo",
}


def _blend(color: str, base: str, t: float) -> str:
    """Mix `color` into `base`; t=0 gives base, t=1 gives color."""
    c = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(base[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(bv + (cv - bv) * t):02x}" for cv, bv in zip(c, b))


def _round_rect(c: tk.Canvas, x1: float, y1: float, x2: float, y2: float, r: float, **kw: Any) -> int:
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return c.create_polygon(pts, smooth=True, **kw)


def _dark_title_bar(win: tk.Misc) -> None:
    try:
        from ctypes import byref, c_int, sizeof, windll  # type: ignore[attr-defined]
        win.update_idletasks()
        hwnd = windll.user32.GetParent(win.winfo_id())
        value = c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new, old builds)
            if windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, byref(value), sizeof(value)) == 0:
                break
    except (ImportError, AttributeError, OSError):
        pass


def _open_url(url: str) -> bool:
    try:
        os.startfile(url)  # type: ignore[attr-defined]
        return True
    except (AttributeError, OSError):
        return webbrowser.open(url)


class FlatButton(tk.Canvas):
    # fill, hover fill, text, outline, disabled fill
    STYLES = {
        "primary": (ACCENT, ACCENT_HOVER, "#ffffff", ACCENT, "#22314f"),
        "secondary": ("#222833", "#2c3341", TEXT, BORDER, "#1a1f27"),
        "danger": ("#2a191e", "#3b1f26", "#ff8a8a", "#4a2a31", "#1d181b"),
        "ghost": (CARD, CARD_HOVER, MUTED, CARD, CARD),
    }

    def __init__(self, parent: tk.Misc, text: str, command: Callable[[], None], kind: str = "secondary",
                 scale: float = 1.0, size: int = 10, pad_x: int = 16, height: int = 36, bg: str = CARD) -> None:
        self._font = tkfont.Font(family=FONT, size=size, weight="bold" if kind == "primary" else "normal")
        self._scale = scale
        self._pad_x = int(pad_x * scale)
        self._bh = int(height * scale)
        super().__init__(parent, height=self._bh, width=10, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self._fill, self._hover_fill, self._fg, self._outline, self._disabled_fill = self.STYLES[kind]
        self._command = command
        self._enabled = True
        self._hovering = False
        self._text = text
        self._draw()
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", self._click)

    def _draw(self) -> None:
        self.delete("all")
        w = self._font.measure(self._text) + 2 * self._pad_x
        self.configure(width=w)
        self._bw = w
        self._shape = _round_rect(self, 1, 1, w - 1, self._bh - 1, int(8 * self._scale))
        self._label = self.create_text(w / 2, self._bh / 2, text=self._text, font=self._font)
        self._paint()

    def _paint(self) -> None:
        if not self._enabled:
            fill, outline, fg = self._disabled_fill, self._disabled_fill, FAINT
        elif self._hovering:
            fill, outline, fg = self._hover_fill, self._hover_fill, self._fg
        else:
            fill, outline, fg = self._fill, self._outline, self._fg
        self.itemconfig(self._shape, fill=fill, outline=outline)
        self.itemconfig(self._label, fill=fg)

    def _set_hover(self, hovering: bool) -> None:
        self._hovering = hovering
        self._paint()

    def _click(self, event: tk.Event) -> None:
        if self._enabled and 0 <= event.x <= self._bw and 0 <= event.y <= self._bh:
            self._command()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        self.configure(cursor="hand2" if enabled else "arrow")
        self._paint()

    def set_text(self, text: str) -> None:
        if text != self._text:
            self._text = text
            self._draw()


class Pill(tk.Canvas):
    def __init__(self, parent: tk.Misc, scale: float, bg: str = BG) -> None:
        self._s = scale
        self._bg = bg
        self._font = tkfont.Font(family=FONT, size=9, weight="bold")
        super().__init__(parent, height=int(30 * scale), width=10, bg=bg, highlightthickness=0)

    def set(self, text: str, color: str) -> None:
        s = self._s
        h = int(30 * s)
        w = self._font.measure(text) + int(40 * s)
        self.delete("all")
        self.configure(width=w)
        _round_rect(self, 1, 1, w - 1, h - 1, h / 2 - 1, fill=_blend(color, self._bg, 0.14),
                    outline=_blend(color, self._bg, 0.45))
        self.create_oval(int(13 * s), h / 2 - int(4 * s), int(21 * s), h / 2 + int(4 * s), fill=color, outline="")
        self.create_text(int(29 * s), h / 2, text=text, anchor="w", fill=color, font=self._font)


class ScrollList(tk.Frame):
    def __init__(self, parent: tk.Misc, bg: str = CARD) -> None:
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview,
                                 style="Dark.Vertical.TScrollbar")
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner.bind("<Configure>", lambda _e: self._refresh())
        self.canvas.bind("<Configure>", lambda e: (self.canvas.itemconfigure(self._win, width=e.width),
                                                   self._refresh()))
        self.bind("<Enter>", lambda _e: self.canvas.bind_all("<MouseWheel>", self._wheel))
        self.bind("<Leave>", lambda _e: self.canvas.unbind_all("<MouseWheel>"))

    def _refresh(self) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        overflow = self.inner.winfo_reqheight() > self.canvas.winfo_height() > 1
        if overflow and not self.bar.winfo_ismapped():
            self.bar.pack(side="right", fill="y", before=self.canvas)
        elif not overflow and self.bar.winfo_ismapped():
            self.bar.pack_forget()
            self.canvas.yview_moveto(0)

    def _wheel(self, event: tk.Event) -> None:
        if self.inner.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-event.delta / 120), "units")


class Dialog(tk.Toplevel):
    """Dark modal dialog. `buttons` is [(label, value, kind)]; the last one is the default."""

    def __init__(self, parent: tk.Tk, heading: str, message: str, buttons: list, scale: float,
                 tone: str = ACCENT, password: bool = False) -> None:
        super().__init__(parent)
        self.withdraw()
        self.title("Car Control")
        self.configure(bg=CARD)
        self.resizable(False, False)
        self.transient(parent)
        self.result: Any = None
        self.password_value = ""
        s = lambda v: int(v * scale)  # noqa: E731

        body = tk.Frame(self, bg=CARD)
        body.pack(fill="both", expand=True, padx=s(24), pady=(s(22), s(8)))
        tk.Frame(body, bg=tone, width=s(4)).pack(side="left", fill="y", padx=(0, s(16)))
        text = tk.Frame(body, bg=CARD)
        text.pack(side="left", fill="both", expand=True)
        tk.Label(text, text=heading, bg=CARD, fg=TEXT, font=(FONT, 13, "bold"), anchor="w",
                 justify="left", wraplength=s(430)).pack(fill="x")
        if message:
            tk.Label(text, text=message, bg=CARD, fg=MUTED, font=(FONT, 10), anchor="w",
                     justify="left", wraplength=s(430)).pack(fill="x", pady=(s(6), 0))

        self.entry: Optional[tk.Entry] = None
        if password:
            self._pw = tk.StringVar()
            wrap = tk.Frame(text, bg=FIELD, highlightthickness=1, highlightbackground=BORDER)
            wrap.pack(fill="x", pady=(s(16), s(6)))
            self.entry = tk.Entry(wrap, textvariable=self._pw, show="\u2022", bg=FIELD, fg=TEXT,
                                  insertbackground=TEXT, relief="flat", bd=0, highlightthickness=0, font=(FONT, 11))
            self.entry.pack(fill="x", padx=s(12), pady=s(9))
            self.entry.bind("<FocusIn>", lambda _e: wrap.configure(highlightbackground=ACCENT))
            self.entry.bind("<FocusOut>", lambda _e: wrap.configure(highlightbackground=BORDER))
            show = tk.BooleanVar(value=False)
            tk.Checkbutton(text, text="Show password", variable=show,
                           command=lambda: self.entry.configure(show="" if show.get() else "\u2022"),
                           bg=CARD, fg=MUTED, activebackground=CARD, activeforeground=TEXT,
                           selectcolor=FIELD, font=(FONT, 9), bd=0, highlightthickness=0).pack(anchor="w")

        row = tk.Frame(self, bg=CARD)
        row.pack(fill="x", padx=s(24), pady=(s(12), s(22)))
        for label, value, kind in reversed(buttons):
            FlatButton(row, label, lambda v=value: self._close(v), kind, scale, bg=CARD).pack(
                side="right", padx=(s(8), 0))
        default = buttons[-1][1]
        cancel = buttons[0][1]
        self.bind("<Return>", lambda _e: self._close(default))
        self.bind("<Escape>", lambda _e: self._close(cancel))
        self.protocol("WM_DELETE_WINDOW", lambda: self._close(cancel))

        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_reqwidth()) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_reqheight()) // 3
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.deiconify()
        _dark_title_bar(self)
        self.grab_set()
        (self.entry or self).focus_set()
        self.wait_window()

    def _close(self, value: Any) -> None:
        self.result = value
        if self.entry is not None:
            self.password_value = self._pw.get()
        self.grab_release()
        self.destroy()


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #

class CarControlApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.settings = load_settings()
        self.host: Optional[str] = None
        self.status: Optional[dict[str, Any]] = None
        self.ui_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self.beacons = BeaconListener()
        self._fail_count = 0
        self._seen_wifi_result = 0.0
        self._pending_switch: Optional[str] = None
        self._opening_web = False
        self._networks: list[dict[str, Any]] = []
        self._row_buttons: list[FlatButton] = []
        self._manual_host: str = self.settings.get("manual_ip", "")
        self._car_url: Optional[str] = None
        self._online = False
        self._sync_started = False

        self.ui_scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        root.title("Car Control")
        root.configure(bg=BG)
        w = int(760 * self.ui_scale)
        h = min(int(780 * self.ui_scale), int(root.winfo_screenheight() * 0.9))
        root.geometry(f"{w}x{h}")
        root.minsize(int(640 * self.ui_scale), int(600 * self.ui_scale) if h >= int(600 * self.ui_scale) else h)
        self._build_ui()
        _dark_title_bar(root)
        self.root.after(100, self._drain_ui_queue)
        threading.Thread(target=self._monitor_loop, daemon=True).start()

    def S(self, v: float) -> int:
        return int(v * self.ui_scale)

    # ------------------------------------------------------------------ UI --
    def _build_ui(self) -> None:
        S = self.S
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Dark.Vertical.TScrollbar", gripcount=0, background="#2a303c", darkcolor="#2a303c",
                        lightcolor="#2a303c", troughcolor=CARD, bordercolor=CARD, arrowcolor=MUTED,
                        relief="flat", arrowsize=S(12))
        style.map("Dark.Vertical.TScrollbar", background=[("active", "#384050")])

        page = tk.Frame(self.root, bg=BG)
        page.pack(fill="both", expand=True, padx=S(22), pady=(S(18), S(20)))

        # Header
        header = tk.Frame(page, bg=BG)
        header.pack(fill="x", pady=(0, S(14)))
        titles = tk.Frame(header, bg=BG)
        titles.pack(side="left")
        tk.Label(titles, text="Car Control", bg=BG, fg=TEXT, font=(FONT, 19, "bold")).pack(anchor="w")
        tk.Label(titles, text="Orange Pi car  \u00b7  Wi-Fi and app launcher", bg=BG, fg=MUTED,
                 font=(FONT, 10)).pack(anchor="w")
        self.pill = Pill(header, self.ui_scale, bg=BG)
        self.pill.pack(side="right", anchor="n", pady=(S(6), 0))
        self.pill.set("Searching", WARN)
        self.sync_label = tk.Label(header, text="", bg=BG, fg=MUTED, font=(FONT, 9))
        self.sync_label.pack(side="right", anchor="n", padx=(0, S(12)), pady=(S(12), 0))

        # Connection card
        conn = self._card(page)
        conn.pack(fill="x")
        inner = tk.Frame(conn, bg=CARD)
        inner.pack(fill="x", padx=S(20), pady=(S(16), S(16)))
        tk.Label(inner, text="ORANGE PI", bg=CARD, fg=FAINT, font=(FONT, 8, "bold")).pack(anchor="w")
        self.pi_label = tk.Label(inner, text="Looking for your Pi...", bg=CARD, fg=TEXT,
                                 font=(FONT, 15, "bold"), anchor="w")
        self.pi_label.pack(fill="x", pady=(S(2), 0))
        self.pi_detail = tk.Label(inner, text="", bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w",
                                  justify="left", wraplength=S(660))

        tiles = tk.Frame(inner, bg=CARD)
        tiles.pack(fill="x", pady=(S(12), 0))
        self.tiles: dict[str, tk.Label] = {}
        for i, (key, title) in enumerate((("ip", "Address"), ("signal", "Signal"),
                                          ("band", "Band"), ("host", "Hostname"))):
            tile = tk.Frame(tiles, bg=FIELD, highlightthickness=1, highlightbackground=BORDER)
            tile.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else S(10), 0))
            tiles.columnconfigure(i, weight=1, uniform="tiles")
            tk.Label(tile, text=title.upper(), bg=FIELD, fg=FAINT, font=(FONT, 7, "bold")).pack(
                anchor="w", padx=S(12), pady=(S(9), 0))
            value = tk.Label(tile, text="\u2014", bg=FIELD, fg=TEXT, font=(FONT, 11, "bold"))
            value.pack(anchor="w", padx=S(12), pady=(0, S(9)))
            self.tiles[key] = value

        manual = tk.Frame(inner, bg=CARD)
        manual.pack(fill="x", pady=(S(12), 0))
        tk.Label(manual, text="Pi address (optional)", bg=CARD, fg=FAINT, font=(FONT, 9)).pack(side="left")
        self.manual_ip = tk.StringVar(value=self._manual_host)
        wrap = tk.Frame(manual, bg=FIELD, highlightthickness=1, highlightbackground=BORDER)
        wrap.pack(side="left", padx=(S(10), S(8)))
        entry = tk.Entry(wrap, textvariable=self.manual_ip, bg=FIELD, fg=TEXT, insertbackground=TEXT,
                         relief="flat", bd=0, highlightthickness=0, width=18, font=(FONT, 10))
        entry.pack(padx=S(8), pady=S(5))
        entry.bind("<FocusIn>", lambda _e: wrap.configure(highlightbackground=ACCENT))
        entry.bind("<FocusOut>", lambda _e: wrap.configure(highlightbackground=BORDER))
        entry.bind("<Return>", lambda _e: self._search_now())
        FlatButton(manual, "Search", self._search_now, "secondary", self.ui_scale, size=9,
                   pad_x=12, height=30).pack(side="left")
        self.shutdown_btn = FlatButton(manual, "\u23fb  Shut down Pi", self._shutdown_pi, "danger",
                                       self.ui_scale, size=9, pad_x=12, height=30)
        self.shutdown_btn.pack(side="right")

        # Car card (packed before the Wi-Fi card so it always keeps its space)
        car = self._card(page)
        car.pack(side="bottom", fill="x", pady=(S(14), 0))
        cin = tk.Frame(car, bg=CARD)
        cin.pack(fill="x", padx=S(20), pady=S(18))
        top = tk.Frame(cin, bg=CARD)
        top.pack(fill="x")
        tk.Label(top, text="Car app", bg=CARD, fg=TEXT, font=(FONT, 12, "bold")).pack(side="left")
        self.car_dot = tk.Canvas(top, width=S(10), height=S(10), bg=CARD, highlightthickness=0)
        self.car_dot.pack(side="left", padx=(S(14), S(6)))
        self._car_dot_id = self.car_dot.create_oval(1, 1, S(9), S(9), fill=FAINT, outline="")
        self.car_label = tk.Label(top, text="Unknown", bg=CARD, fg=MUTED, font=(FONT, 9))
        self.car_label.pack(side="left")
        self.url_label = tk.Label(top, text="", bg=CARD, fg=ACCENT, font=(FONT, 9, "underline"), cursor="hand2")
        self.url_label.pack(side="right")
        self.url_label.bind("<Button-1>", lambda _e: self._car_url and _open_url(self._car_url))

        tk.Label(cin, text="MODE", bg=CARD, fg=FAINT, font=(FONT, 8, "bold")).pack(anchor="w", pady=(S(14), S(6)))
        seg = tk.Frame(cin, bg=FIELD, highlightthickness=1, highlightbackground=BORDER)
        seg.pack(anchor="w")
        saved_mode = self.settings.get("mode", "idle")
        self.mode = tk.StringVar(value=saved_mode if saved_mode in MODES else "idle")
        self._mode_labels: dict[str, tk.Label] = {}
        for m in MODES:
            lbl = tk.Label(seg, text=MODE_LABELS[m], bg=FIELD, fg=MUTED, font=(FONT, 9),
                           padx=S(12), pady=S(6), cursor="hand2")
            lbl.pack(side="left", padx=S(2), pady=S(2))
            lbl.bind("<Button-1>", lambda _e, m=m: self._select_mode(m))
            lbl.bind("<Enter>", lambda _e, m=m: self._hover_mode(m, True))
            lbl.bind("<Leave>", lambda _e, m=m: self._hover_mode(m, False))
            self._mode_labels[m] = lbl
        self._paint_modes()

        actions = tk.Frame(cin, bg=CARD)
        actions.pack(fill="x", pady=(S(16), 0))
        self.start_btn = FlatButton(actions, "\u25b6  Start", self._start_car, "primary", self.ui_scale,
                                    size=10, pad_x=22, height=40)
        self.start_btn.pack(side="left")
        self.open_btn = FlatButton(actions, "Open car app", self._open_car_app, "secondary", self.ui_scale,
                                   height=40)
        self.open_btn.pack(side="left", padx=(S(10), 0))
        self.stop_btn = FlatButton(actions, "\u25a0  Stop", self._stop_car, "danger", self.ui_scale, height=40)
        self.stop_btn.pack(side="left", padx=(S(10), 0))
        FlatButton(actions, "View log", self._show_log, "ghost", self.ui_scale, height=40).pack(side="right")
        FlatButton(actions, "Wiring", self._open_wiring, "ghost", self.ui_scale, height=40).pack(side="right", padx=(0, S(6)))

        # Wi-Fi card
        wifi = self._card(page)
        wifi.pack(fill="both", expand=True, pady=(S(14), 0))
        whead = tk.Frame(wifi, bg=CARD)
        whead.pack(fill="x", padx=S(20), pady=(S(16), S(10)))
        tk.Label(whead, text="Wi-Fi networks", bg=CARD, fg=TEXT, font=(FONT, 12, "bold")).pack(side="left")
        self.wifi_msg = tk.Label(whead, text="", bg=CARD, fg=MUTED, font=(FONT, 9))
        self.wifi_msg.pack(side="left", padx=S(12))
        self.scan_btn = FlatButton(whead, "\u21bb  Refresh", self._scan, "ghost", self.ui_scale,
                                   size=9, pad_x=12, height=30)
        self.scan_btn.pack(side="right")
        tk.Frame(wifi, bg=BORDER, height=1).pack(fill="x")
        self.net_list = ScrollList(wifi, bg=CARD)
        self.net_list.pack(fill="both", expand=True, padx=(0, S(2)), pady=(0, S(2)))
        self._render_networks(placeholder="Networks appear here once the Pi is found.")

        self._set_controls_enabled(False)

    def _card(self, parent: tk.Misc) -> tk.Frame:
        return tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER)

    def _select_mode(self, mode: str) -> None:
        self.mode.set(mode)
        self._paint_modes()

    def _hover_mode(self, mode: str, hovering: bool) -> None:
        if mode != self.mode.get():
            self._mode_labels[mode].configure(fg=TEXT if hovering else MUTED,
                                              bg=CARD_HOVER if hovering else FIELD)

    def _paint_modes(self) -> None:
        for m, lbl in self._mode_labels.items():
            selected = m == self.mode.get()
            lbl.configure(bg=ACCENT if selected else FIELD, fg="#ffffff" if selected else MUTED,
                          font=(FONT, 9, "bold") if selected else (FONT, 9))

    def _set_controls_enabled(self, enabled: bool) -> None:
        self._online = enabled
        buttons = [self.scan_btn, self.stop_btn, self.shutdown_btn, *self._row_buttons]
        if not self._opening_web:
            buttons += [self.start_btn, self.open_btn]
        for b in buttons:
            b.set_enabled(enabled)

    def _drain_ui_queue(self) -> None:
        try:
            while True:
                self.ui_queue.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(100, self._drain_ui_queue)

    def _ui(self, fn: Callable[[], None]) -> None:
        self.ui_queue.put(fn)

    def _bg(self, work: Callable[[], Any], done: Optional[Callable[[Any], None]] = None,
            error: Optional[Callable[[str], None]] = None) -> None:
        def run() -> None:
            try:
                result = work()
            except AgentError as exc:
                msg = str(exc)
                self._ui(lambda: (error or self._show_error)(msg))
                return
            if done is not None:
                self._ui(lambda: done(result))
        threading.Thread(target=run, daemon=True).start()

    def _dialog(self, heading: str, message: str = "", buttons: Optional[list] = None,
                tone: str = ACCENT, password: bool = False) -> Dialog:
        return Dialog(self.root, heading, message, buttons or [("OK", True, "primary")],
                      self.ui_scale, tone, password)

    def _show_error(self, msg: str) -> None:
        self._dialog("Something went wrong", msg, tone=BAD)

    # ------------------------------------------------------------- Monitor --
    def _candidate_hosts(self) -> list[str]:
        hosts: list[str] = []
        manual = self._manual_host
        if manual:
            hosts.append(manual)
        hosts += self.beacons.recent()
        if self.settings.get("last_ip"):
            hosts.append(self.settings["last_ip"])
        hosts += list(FALLBACK_HOSTS)
        return list(dict.fromkeys(hosts))

    def _find_pi(self) -> Optional[tuple[str, dict[str, Any]]]:
        candidates = [d["ip"] for d in discover()] + self._candidate_hosts()
        for host in dict.fromkeys(candidates):
            try:
                return host, agent_request(host, "GET", "/status", timeout=2.0)
            except AgentError:
                continue
        return None

    def _monitor_loop(self) -> None:
        while True:
            host = self.host
            if host is None:
                found = self._find_pi()
                if found:
                    self.host, status = found
                    self._fail_count = 0
                    self.settings["last_ip"] = self.host
                    save_settings(self.settings)
                    self._ui(lambda s=status: self._on_status(s, first=True))
                else:
                    self._ui(self._on_offline)
            else:
                try:
                    status = agent_request(host, "GET", "/status")
                    self._fail_count = 0
                    self._ui(lambda s=status: self._on_status(s))
                except AgentError:
                    self._fail_count += 1
                    if self._fail_count >= 2:
                        self.host = None
                        self._ui(self._on_offline)
            time.sleep(POLL_S)

    def _search_now(self) -> None:
        self._manual_host = self.manual_ip.get().strip()
        self.settings["manual_ip"] = self._manual_host
        save_settings(self.settings)
        self.host = None
        self.pill.set("Searching", WARN)
        self.pi_label.config(text="Looking for your Pi...")

    def _set_tiles(self, ip: str = "\u2014", signal: str = "\u2014", band: str = "\u2014",
                   host: str = "\u2014") -> None:
        for key, value in (("ip", ip), ("signal", signal), ("band", band), ("host", host)):
            self.tiles[key].config(text=value, fg=TEXT if value != "\u2014" else FAINT)

    def _set_detail(self, text: str) -> None:
        self.pi_detail.config(text=text)
        if text:
            self.pi_detail.pack(fill="x", pady=(self.S(2), 0), after=self.pi_label)
        else:
            self.pi_detail.pack_forget()

    def _on_offline(self) -> None:
        self.status = None
        self._set_tiles()
        if self._pending_switch:
            self.pill.set("Switching Wi-Fi", WARN)
            self.pi_label.config(text=f"Moving the Pi to \u201c{self._pending_switch}\u201d")
            self._set_detail((
                f"Connect this laptop to \u201c{self._pending_switch}\u201d too and the Pi will reappear here. "
                "If the Pi cannot join, it returns to its previous Wi-Fi within about a minute."))
        else:
            self.pill.set("Offline", BAD)
            self.pi_label.config(text="Pi not found")
            self._set_detail((
                "Check that the Pi is powered (it needs about a minute to boot) and that this laptop is on "
                "the same Wi-Fi. If you know the Pi's address, enter it below and press Search."))
        self._render_car({}, unknown=True)
        self._set_controls_enabled(False)

    def _on_status(self, status: dict[str, Any], first: bool = False) -> None:
        self.status = status
        wifi = status.get("wifi") or {}
        ssid = wifi.get("ssid") or wifi.get("connection") or "unknown network"
        self.pill.set("Online", GOOD)
        self.pi_label.config(text=f"Connected to {ssid}")
        self._set_detail("")
        freq = wifi.get("frequency_mhz")
        self._set_tiles(
            ip=self.host or "\u2014",
            signal=f"{wifi['signal']}%" if wifi.get("signal") is not None else "\u2014",
            band=("5 GHz" if freq > 4000 else "2.4 GHz") if freq else "\u2014",
            host=status.get("hostname") or "\u2014",
        )
        self._set_controls_enabled(True)

        result = status.get("wifi_last_result") or {}
        is_new = result.get("time", 0) > self._seen_wifi_result
        if is_new and result.get("state") in ("connected", "failed"):
            self._seen_wifi_result = result["time"]
            if self._pending_switch:
                self._pending_switch = None
                if result["state"] == "failed":
                    self.wifi_msg.config(text="")
                    self._dialog(f"Could not join \u201c{result.get('ssid')}\u201d",
                                 f"{result.get('message')}. The Pi is back on \u201c{ssid}\u201d.", tone=WARN)
                else:
                    self.wifi_msg.config(text=f"Joined \u201c{result.get('ssid')}\u201d", fg=GOOD)
                self._scan()
                first = False
        if first and not self._networks:
            self._scan()
        if first and not self._sync_started:
            self._sync_started = True
            self._auto_sync_from_pi()

        self._render_car(status.get("car") or {})

    def _render_car(self, car: dict[str, Any], unknown: bool = False) -> None:
        self._car_url = None
        if unknown:
            color, text = FAINT, "Unknown (Pi not reachable)"
        elif car.get("running"):
            mode = MODE_LABELS.get(car.get("mode") or "", car.get("mode") or "?")
            if car.get("web_ready"):
                color, text = GOOD, f"Running  \u00b7  {mode}"
                self._car_url = f"http://{self.host}:{car.get('web_port', 8080)}/"
            else:
                color, text = WARN, f"Starting  \u00b7  {mode}"
            if car.get("started_outside_app"):
                text += "  \u00b7  started outside this app"
        elif car.get("last_exit") not in (None, 0):
            color, text = BAD, f"Stopped with an error (code {car['last_exit']})  \u00b7  see log"
        else:
            color, text = FAINT, "Not running"
        self.car_dot.itemconfig(self._car_dot_id, fill=color)
        self.car_label.config(text=text, fg=TEXT if color in (GOOD, WARN) else MUTED)
        self.url_label.config(text=self._car_url or "")

    # ---------------------------------------------------------------- Wi-Fi --
    def _render_networks(self, placeholder: Optional[str] = None) -> None:
        inner = self.net_list.inner
        for child in inner.winfo_children():
            child.destroy()
        self._row_buttons = []
        if placeholder or not self._networks:
            tk.Label(inner, text=placeholder or "No networks found. Press Refresh.", bg=CARD, fg=FAINT,
                     font=(FONT, 10)).pack(pady=self.S(28))
            return
        for i, net in enumerate(self._networks):
            if i:
                tk.Frame(inner, bg=BORDER, height=1).pack(fill="x", padx=self.S(20))
            self._network_row(inner, net)

    def _network_row(self, parent: tk.Frame, net: dict[str, Any]) -> None:
        S = self.S
        current = bool(net.get("in_use"))
        row = tk.Frame(parent, bg=CARD, cursor="hand2")
        row.pack(fill="x")

        bars = tk.Canvas(row, width=S(22), height=S(18), bg=CARD, highlightthickness=0)
        bars.pack(side="left", padx=(S(20), S(14)), pady=S(10))
        level = sum(net.get("signal", 0) >= t for t in (1, 30, 55, 75))
        for b in range(4):
            x = b * S(5.5)
            top_y = S(18) - S(4.5) * (b + 1)
            bars.create_rectangle(x, top_y, x + S(3.5), S(18), outline="",
                                  fill=(GOOD if current else ACCENT) if b < level else BORDER)

        text = tk.Frame(row, bg=CARD)
        text.pack(side="left", fill="x", expand=True)
        tk.Label(text, text=net["ssid"], bg=CARD, fg=TEXT, anchor="w",
                 font=(FONT, 10, "bold") if current else (FONT, 10)).pack(fill="x")
        freq = net.get("frequency_mhz") or 0
        band = "5 GHz" if freq > 4000 else "2.4 GHz"
        sec = net.get("security") or "Open"
        tk.Label(text, text=f"{band}  \u00b7  {sec}  \u00b7  {net.get('signal', 0)}%", bg=CARD, fg=MUTED,
                 anchor="w", font=(FONT, 8)).pack(fill="x")

        right = tk.Frame(row, bg=CARD)
        right.pack(side="right", padx=S(20))
        if current:
            tk.Label(right, text="\u2713  Connected", bg=CARD, fg=GOOD, font=(FONT, 9, "bold")).pack(side="right")
        else:
            btn = FlatButton(right, "Connect", lambda n=net: self._connect_network(n), "secondary",
                             self.ui_scale, size=9, pad_x=14, height=30)
            btn.pack(side="right")
            btn.set_enabled(self._online)
            self._row_buttons.append(btn)
            if net.get("saved"):
                tk.Label(right, text="Saved", bg=CARD, fg=FAINT, font=(FONT, 8)).pack(side="right", padx=S(12))

        def paint(widget: tk.Misc, color: str) -> None:
            try:
                widget.configure(bg=color)
            except tk.TclError:
                pass
            for child in widget.winfo_children():
                paint(child, color)

        def on_enter(_e: tk.Event) -> None:
            paint(row, CARD_HOVER)

        def on_leave(_e: tk.Event) -> None:
            under = row.winfo_containing(*row.winfo_pointerxy())
            if under is None or not str(under).startswith(str(row)):
                paint(row, CARD)

        def bind_all(widget: tk.Misc) -> None:
            widget.bind("<Enter>", on_enter, add="+")
            widget.bind("<Leave>", on_leave, add="+")
            if not isinstance(widget, FlatButton):
                widget.bind("<Double-1>", lambda _e, n=net: self._connect_network(n), add="+")
            for child in widget.winfo_children():
                bind_all(child)

        bind_all(row)

    def _scan(self) -> None:
        host = self.host
        if not host:
            return
        self.scan_btn.set_enabled(False)
        self.wifi_msg.config(text="Scanning...", fg=MUTED)

        def done(result: dict[str, Any]) -> None:
            self.scan_btn.set_enabled(self._online)
            if self.wifi_msg.cget("text") == "Scanning...":
                self.wifi_msg.config(text="")
            self._networks = result.get("networks", [])
            self._render_networks()

        def error(msg: str) -> None:
            self.scan_btn.set_enabled(self._online)
            self.wifi_msg.config(text="Scan failed", fg=BAD)
            self._show_error(msg)

        self._bg(lambda: agent_request(host, "GET", "/wifi/scan", timeout=40), done, error)

    def _connect_network(self, net: dict[str, Any]) -> None:
        host = self.host
        if not host or not self._online:
            return
        ssid = net["ssid"]
        if net.get("in_use"):
            self._dialog(f"Already on \u201c{ssid}\u201d", "The Pi is connected to this network.")
            return

        password: Optional[str]
        if net.get("saved"):
            choice = self._dialog(
                f"Join \u201c{ssid}\u201d", "The Pi already knows this network.",
                [("Cancel", None, "ghost"), ("New password", "new", "secondary"),
                 ("Use saved password", "saved", "primary")]).result
            if choice is None:
                return
            password = None if choice == "saved" else self._ask_password(ssid, net)
            if choice == "new" and password is None:
                return
        elif not net.get("security"):
            if not self._dialog(f"Join \u201c{ssid}\u201d?", "This is an open network with no password.",
                                [("Cancel", False, "ghost"), ("Connect", True, "primary")]).result:
                return
            password = ""
        else:
            password = self._ask_password(ssid, net)
            if password is None:
                return

        current = ((self.status or {}).get("wifi") or {}).get("ssid") or "its current network"
        if not self._dialog(
                f"Move the Pi to \u201c{ssid}\u201d?",
                f"The Pi will leave \u201c{current}\u201d. If this laptop is not on \u201c{ssid}\u201d, the Pi "
                f"will disappear from this app until you connect the laptop to \u201c{ssid}\u201d too.\n\n"
                f"If the password is wrong, the Pi returns to \u201c{current}\u201d within about a minute.",
                [("Cancel", False, "ghost"), ("Move Pi", True, "primary")], tone=WARN).result:
            return

        def done(_result: Any) -> None:
            self._pending_switch = ssid
            self.wifi_msg.config(text=f"Switching to \u201c{ssid}\u201d...", fg=WARN)

        self._bg(lambda: agent_request(host, "POST", "/wifi/connect", {"ssid": ssid, "password": password}),
                 done)

    def _ask_password(self, ssid: str, net: dict[str, Any]) -> Optional[str]:
        while True:
            d = self._dialog(f"Password for \u201c{ssid}\u201d", "The Pi saves it so it can reconnect later.",
                             [("Cancel", None, "ghost"), ("Continue", True, "primary")], password=True)
            if d.result is None:
                return None
            pw = d.password_value
            if "WEP" in (net.get("security") or "").upper() or 8 <= len(pw) <= 63:
                return pw
            self._dialog("Check the password", "Wi-Fi passwords are 8 to 63 characters long.", tone=WARN)

    # -------------------------------------------------------------- Car app --
    def _remember_mode(self) -> str:
        mode = self.mode.get()
        self.settings["mode"] = mode
        save_settings(self.settings)
        return mode

    def _start_car(self) -> None:
        self._launch_car_app(start=True)

    def _open_car_app(self) -> None:
        self._launch_car_app(start=False)

    def _auto_sync_from_pi(self) -> None:
        """Pull latest tracked code from the Orange Pi on startup so every laptop stays identical."""
        host = self.host
        here = Path(__file__).resolve().parent
        if not host or here.name != "pc_app":
            return
        repo_root = here.parent
        self.sync_label.config(text="Checking sync...", fg=MUTED)

        def _git(*args: str, env: Optional[dict[str, str]] = None, timeout: float = 12.0) -> subprocess.CompletedProcess:
            kw: dict[str, Any] = {"capture_output": True, "text": True, "timeout": timeout}
            if env is not None:
                kw["env"] = env
            if os.name == "nt":
                kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            return subprocess.run(["git", "-C", str(repo_root), *args], **kw)

        def work() -> tuple[str, bool]:
            self_path = Path(__file__).resolve()
            self_before = self_path.read_bytes() if self_path.exists() else b""
            has_git = (repo_root / ".git").exists() and shutil.which("git") is not None

            # Protect unsaved local edits on a dev laptop from being overwritten automatically
            if has_git:
                st = _git("status", "--porcelain")
                if st.returncode == 0 and st.stdout.strip():
                    return "Sync paused (local edits)", False

            info: Optional[dict[str, Any]] = None
            try:
                info = agent_request(host, "GET", "/repo/info", timeout=4.0)
            except AgentError:
                info = None

            pi_head = str((info or {}).get("head") or "")

            # 1. Clean Git clone with passwordless SSH available -> ff-only pull keeps Git history in sync
            if has_git:
                try:
                    cur = _git("rev-parse", "HEAD")
                    cur_head = cur.stdout.strip() if cur.returncode == 0 else ""
                    if pi_head and cur_head == pi_head:
                        return f"Synced \u00b7 {pi_head[:7]}", False
                    git_env = dict(os.environ, GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=3")
                    pull = _git("pull", "--ff-only", f"ssh://orangepi@{host}/home/orangepi/car_app", "main",
                                env=git_env, timeout=15.0)
                    if pull.returncode == 0:
                        new_head = _git("rev-parse", "HEAD").stdout.strip()[:7]
                        relaunch = (self_path.read_bytes() if self_path.exists() else b"") != self_before
                        return f"Synced \u00b7 {new_head}", relaunch
                except (OSError, subprocess.SubprocessError):
                    pass

            if not info or not pi_head:
                return "", False

            # 2. HTTP ZIP sync from car-agent (works on any laptop without Git or SSH keys)
            manifest_path = SETTINGS_FILE.parent / "synced_manifest.json"
            prev_files: list[str] = []
            prev_head = ""
            try:
                mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
                prev_files = list(mdata.get("files") or [])
                prev_head = str(mdata.get("head") or "")
            except (OSError, ValueError):
                pass

            pi_files = [str(p).replace("\\", "/") for p in (info.get("files") or [])]
            if prev_head == pi_head and all((repo_root / rel).exists() for rel in pi_files):
                return f"Synced \u00b7 {pi_head[:7]}", False

            raw_zip = agent_raw(host, "GET", "/repo/archive", timeout=25.0)
            root_res = repo_root.resolve()
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    rel = member.filename.lstrip("/")
                    dest = (repo_root / rel).resolve()
                    if root_res not in dest.parents:
                        continue
                    data = zf.read(member.filename)
                    if not dest.exists() or dest.read_bytes() != data:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(data)

            pi_set = set(pi_files)
            for old_rel in prev_files:
                if old_rel not in pi_set:
                    old_path = (repo_root / old_rel).resolve()
                    if root_res in old_path.parents and old_path.is_file():
                        old_path.unlink(missing_ok=True)

            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(json.dumps({"head": pi_head, "files": pi_files}), encoding="utf-8")
            relaunch = (self_path.read_bytes() if self_path.exists() else b"") != self_before
            return f"Updated \u00b7 {pi_head[:7]}", relaunch

        def done(res: tuple[str, bool]) -> None:
            label, relaunch = res
            if label:
                color = WARN if "paused" in label else GOOD
                self.sync_label.config(text=label, fg=color)
            else:
                self.sync_label.config(text="")
            if relaunch:
                subprocess.Popen([sys.executable, str(Path(__file__).resolve())])
                self.root.destroy()

        self._bg(work, done, lambda _msg: self.sync_label.config(text=""))

    def _stop_car(self) -> None:
        host = self.host
        if not host:
            return
        self.car_dot.itemconfig(self._car_dot_id, fill=WARN)
        self.car_label.config(text="Stopping...", fg=TEXT)
        self._bg(lambda: agent_request(host, "POST", "/car/stop", timeout=30),
                 lambda r: self._render_car(r.get("car") or {}))

    def _shutdown_pi(self) -> None:
        host = self.host
        if not host or not self._online:
            return
        ok = self._dialog(
            "Shut down Orange Pi?",
            "This will stop the car app safely and power off the Orange Pi.",
            [("Cancel", False, "ghost"), ("Shut down Pi", True, "danger")],
            tone=BAD,
        ).result
        if not ok:
            return
        self.pill.set("Shutting down", WARN)
        self.pi_label.config(text="Shutting down Orange Pi...")
        self._set_controls_enabled(False)
        self._bg(
            lambda: agent_request(host, "POST", "/pi/shutdown", timeout=10),
            lambda _r: self._set_detail("Powering off cleanly. Wait until the Pi LED stops blinking before unplugging power."),
        )

    def _launch_car_app(self, start: bool) -> None:
        """Start the car app if asked (or if it is not running), wait for its web page, then open it."""
        host = self.host
        if not host or self._opening_web:
            return
        mode = self._remember_mode()
        car = (self.status or {}).get("car") or {}
        self._opening_web = True
        self.open_btn.set_enabled(False)
        self.start_btn.set_enabled(False)
        self.start_btn.set_text("Starting...")

        def work() -> dict[str, Any]:
            current = car
            if start or not current.get("running"):
                self._ui(lambda: (self.car_dot.itemconfig(self._car_dot_id, fill=WARN),
                                  self.car_label.config(text=f"Starting  \u00b7  {MODE_LABELS[mode]}", fg=TEXT)))
                current = agent_request(host, "POST", "/car/start", {"mode": mode}, timeout=30).get("car", {})
            deadline = time.monotonic() + WEB_READY_TIMEOUT_S
            while not current.get("web_ready"):
                if time.monotonic() > deadline:
                    raise AgentError("The car app did not open its web page within 2 minutes. Check the log.")
                if not current.get("running") and current.get("last_exit") not in (None, 0):
                    raise AgentError("The car app stopped with an error. Check the log for details.")
                time.sleep(2)
                current = agent_request(host, "GET", "/status").get("car", {})
            return current

        def finish() -> None:
            self._opening_web = False
            self.start_btn.set_text("\u25b6  Start")
            for btn in (self.open_btn, self.start_btn):
                btn.set_enabled(self._online)

        def done(current: dict[str, Any]) -> None:
            finish()
            self._render_car(current)
            url = f"http://{host}:{current.get('web_port', 8080)}/"
            if not _open_url(url):
                self._dialog("Open the car app", f"Could not start a browser. Open this address manually:\n{url}")

        def error(msg: str) -> None:
            finish()
            self._show_error(msg)

        self._bg(work, done, error)

    def _open_wiring(self) -> None:
        if self._car_url:
            _open_url(self._car_url.rstrip("/") + "/wiring")
            return
        local_bundled = Path(__file__).resolve().parent.parent / "docs" / "wiring_diagram.html"
        host = self.host
        if host and self._online:
            def fetch() -> Path:
                res = agent_request(host, "GET", "/wiring", timeout=5.0)
                html = res.get("html")
                if not html:
                    raise AgentError("Wiring diagram unavailable.")
                cache = SETTINGS_FILE.parent / "wiring_diagram.html"
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(html, encoding="utf-8")
                return cache

            def done(path: Path) -> None:
                _open_url(path.resolve().as_uri())

            def fail(_msg: str) -> None:
                if local_bundled.exists():
                    _open_url(local_bundled.resolve().as_uri())
                else:
                    self._show_error(_msg)

            self._bg(fetch, done, fail)
            return
        if local_bundled.exists():
            _open_url(local_bundled.resolve().as_uri())
        else:
            self._dialog("Wiring diagram", "Connect to the Pi first or open docs/wiring_diagram.html.")

    def _show_log(self) -> None:
        host = self.host
        if not host:
            return

        def done(result: dict[str, Any]) -> None:
            S = self.S
            win = tk.Toplevel(self.root)
            win.title("Car app log")
            win.configure(bg=BG)
            win.geometry(f"{S(860)}x{S(500)}")
            tk.Label(win, text="Car app log", bg=BG, fg=TEXT, font=(FONT, 13, "bold")).pack(
                anchor="w", padx=S(18), pady=(S(14), S(8)))
            frame = tk.Frame(win, bg=FIELD, highlightthickness=1, highlightbackground=BORDER)
            frame.pack(fill="both", expand=True, padx=S(18), pady=(0, S(18)))
            text = tk.Text(frame, wrap="none", font=(MONO, 9), bg=FIELD, fg="#c9d1e0", relief="flat",
                           bd=0, insertbackground=TEXT, padx=S(12), pady=S(10))
            scroll = ttk.Scrollbar(frame, command=text.yview, style="Dark.Vertical.TScrollbar")
            text.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            text.pack(fill="both", expand=True)
            text.tag_configure("warn", foreground=WARN)
            text.tag_configure("head", foreground=ACCENT)
            log = result.get("log") or "(The log is empty: the car app has not been started from this app yet.)"
            for line in log.splitlines():
                tag = "head" if line.startswith("=====") else (
                    "warn" if any(k in line for k in ("WARN", "Error", "error", "denied", "unavailable")) else "")
                text.insert("end", line + "\n", tag)
            text.see("end")
            text.configure(state="disabled")
            _dark_title_bar(win)

        self._bg(lambda: agent_request(host, "GET", "/car/log"), done)


def main() -> None:
    # Must run before tk.Tk() so Tk measures the real screen DPI.
    try:
        from ctypes import windll  # type: ignore[attr-defined]
        windll.shcore.SetProcessDpiAwareness(1)
    except (ImportError, AttributeError, OSError):
        pass
    root = tk.Tk()
    root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72.0)
    CarControlApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
