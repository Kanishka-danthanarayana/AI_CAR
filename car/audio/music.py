"""Internet audio/music streaming player using yt-dlp + mpv over ALSA."""

from __future__ import annotations

import http.client
import json
import os
import random
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

from car.config import detect_alsa_card


_IPC_SOCK = os.path.join(tempfile.gettempdir(), "bumble_mpv.sock")


def _create_ipv4_connection(
    address: tuple[str, int],
    timeout: Optional[float] = None,
    source_address: Optional[tuple[str, int]] = None,
) -> socket.socket:
    """Open a TCP socket preferring IPv4 so requests match `yt-dlp --force-ipv4` signatures."""
    host, port = address
    last_err: Optional[OSError] = None
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        infos = []
    for af, socktype, proto, _canon, sa in infos:
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(af, socktype, proto)
            if timeout is not None:
                sock.settimeout(timeout)
            if source_address is not None:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None:
                sock.close()
    if last_err is not None and infos:
        raise last_err
    return socket.create_connection(address, timeout=timeout, source_address=source_address)


class _IPv4HTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = _create_ipv4_connection((self.host, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        self.sock = _create_ipv4_connection((self.host, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


class _IPv4HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_IPv4HTTPConnection, req)


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


_IPV4_OPENER = urllib.request.build_opener(
    _IPv4HTTPHandler(),
    _IPv4HTTPSHandler(context=ssl.create_default_context()),
)


def urlopen_ipv4(req: urllib.request.Request, timeout: float = 15.0) -> http.client.HTTPResponse:
    """Fetch `req` over IPv4 (including redirects) to avoid YouTube 403 IPv4/IPv6 mismatches."""
    return _IPV4_OPENER.open(req, timeout=timeout)


_PROXY_CHUNK_BYTES = 512 * 1024  # Bounded Range chunk size (avoids YouTube 403 on plain GET / bytes=0-)


def _parse_range_header(range_hdr: Optional[str]) -> tuple[bool, int, Optional[int]]:
    """Parse an HTTP Range header into `(has_range, start, end)`."""
    if not range_hdr:
        return False, 0, None
    m = re.match(r"^\s*bytes=(\d*)-(\d*)\s*$", range_hdr, re.I)
    if not m or (not m.group(1) and not m.group(2)):
        return False, 0, None
    start = int(m.group(1)) if m.group(1) else 0
    end = int(m.group(2)) if m.group(2) else None
    return True, start, end


def _parse_total_len(resp: http.client.HTTPResponse) -> Optional[int]:
    """Return total resource byte length from Content-Range or a 200 Content-Length header."""
    cr = resp.headers.get("Content-Range") or ""
    m = re.search(r"/(\d+)\s*$", cr)
    if m:
        return int(m.group(1))
    if resp.status == 200:
        cl = resp.headers.get("Content-Length") or ""
        if cl.isdigit():
            return int(cl)
    return None


def _send_error_quiet(handler: BaseHTTPRequestHandler, code: int) -> None:
    try:
        handler.send_error(code)
    except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
        pass


def proxy_audio_stream(
    handler: BaseHTTPRequestHandler,
    url: str,
    headers: dict[str, str],
    content_type: str,
    is_active: Callable[[], bool],
    no_store: bool = False,
) -> None:
    """Proxy an upstream audio URL using bounded 512 KB IPv4 Range requests.

    YouTube CDN rejects plain GET and open-ended `Range: bytes=0-` with HTTP 403 on some tracks,
    while allowing bounded `Range: bytes=START-END` chunks. This presents a seamless 200/206
    byte stream to both `mpv` and browser/WebView `<audio>` players.
    """
    has_range, start, req_end = _parse_range_header(handler.headers.get("Range"))
    first_end = min(req_end, start + _PROXY_CHUNK_BYTES - 1) if req_end is not None else (start + _PROXY_CHUNK_BYTES - 1)
    first_req = urllib.request.Request(url, headers={**headers, "Range": f"bytes={start}-{first_end}"})
    try:
        resp = urlopen_ipv4(first_req, timeout=15)
    except urllib.error.HTTPError as err:
        _send_error_quiet(handler, err.code)
        return
    except Exception:
        _send_error_quiet(handler, HTTPStatus.BAD_GATEWAY)
        return

    upstream_status = resp.status
    total_len = _parse_total_len(resp)
    final_end: Optional[int]
    if total_len is not None:
        final_end = min(req_end, total_len - 1) if req_end is not None else (total_len - 1)
    elif upstream_status == 200:
        final_end = None
    else:
        final_end = first_end

    sent_bytes = 0
    client_gone = False
    try:
        if has_range and total_len is not None and final_end is not None:
            handler.send_response(HTTPStatus.PARTIAL_CONTENT)
            handler.send_header("Content-Range", f"bytes {start}-{final_end}/{total_len}")
            handler.send_header("Content-Length", str(max(0, final_end - start + 1)))
        elif has_range and upstream_status == 206:
            handler.send_response(HTTPStatus.PARTIAL_CONTENT)
            for h in ("Content-Range", "Content-Length"):
                val = resp.headers.get(h)
                if val:
                    handler.send_header(h, val)
        else:
            handler.send_response(HTTPStatus.OK)
            if total_len is not None and final_end is not None:
                handler.send_header("Content-Length", str(max(0, final_end - start + 1)))
            else:
                val = resp.headers.get("Content-Length")
                if val:
                    handler.send_header("Content-Length", val)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Accept-Ranges", "bytes")
        if no_store:
            handler.send_header("Cache-Control", "no-store")
        handler.end_headers()

        while is_active():
            chunk = resp.read(32 * 1024)
            if not chunk:
                break
            handler.wfile.write(chunk)
            sent_bytes += len(chunk)
    except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
        client_gone = True
    finally:
        resp.close()

    if client_gone or upstream_status != 206 or total_len is None or final_end is None:
        return

    # Transparently fetch remaining bounded 512 KB chunks until final_end or client disconnect.
    while not client_gone and is_active() and (start + sent_bytes) <= final_end:
        next_start = start + sent_bytes
        next_end = min(final_end, next_start + _PROXY_CHUNK_BYTES - 1)
        chunk_req = urllib.request.Request(url, headers={**headers, "Range": f"bytes={next_start}-{next_end}"})
        try:
            c_resp = urlopen_ipv4(chunk_req, timeout=15)
        except Exception:
            break
        try:
            got_any = False
            while is_active():
                data = c_resp.read(32 * 1024)
                if not data:
                    break
                got_any = True
                handler.wfile.write(data)
                sent_bytes += len(data)
            if not got_any:
                break
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
            client_gone = True
        finally:
            c_resp.close()


_CONTENT_TYPES = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "webm": "audio/webm",
    "opus": "audio/ogg",
    "ogg": "audio/ogg",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
}


class MusicPlayer:
    """Searches and streams songs from the internet to the car speaker and web dashboard."""

    def __init__(self, card_name: str = "sndi2s0", yt_dlp_bin: str = "yt-dlp") -> None:
        self.alsa_device = detect_alsa_card(card_name)
        self.yt_dlp_bin = yt_dlp_bin
        self._lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._generation = 0
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._title: Optional[str] = None
        self._stream_url: Optional[str] = None
        self._stream_headers: dict[str, str] = {}
        self._content_type: str = "audio/mp4"
        self._volume: int = 80
        self._paused: bool = False
        self._tts_ducked: bool = False
        self._paused_pos_s: float = 0.0
        self._queue: deque[str] = deque(maxlen=25)
        self._recent_ids: deque[str] = deque(maxlen=20)
        self._recent_queries: deque[str] = deque(maxlen=6)
        self._auto_next_busy: bool = False
        self._proxy_lock = threading.Lock()
        self._proxy_server: Optional[ThreadingHTTPServer] = None
        self._proxy_port: int = 0

    @property
    def available(self) -> bool:
        return bool(shutil.which(self.yt_dlp_bin) or shutil.which("yt-dlp"))

    @property
    def is_playing(self) -> bool:
        with self._lock:
            if self._stream_url is None:
                return False
            if self._paused or self._tts_ducked:
                return True
            if self._proc is None:
                return True
            rc = self._proc.poll()
            if rc is None:
                return True
            if rc != 0:
                print(f"[WARN] mpv exited unexpectedly (rc={rc}); keeping web stream active")
                self._proc = None
                return True
            return False

    def status(self) -> dict[str, Any]:
        playing = self.is_playing
        with self._lock:
            return {
                "playing": playing,
                "paused": bool(playing and self._paused),
                "title": self._title if playing else None,
                "generation": self._generation if playing else 0,
                "volume": self._volume,
                "queue_len": len(self._queue),
            }

    @property
    def current_title(self) -> Optional[str]:
        with self._lock:
            return self._title if self._stream_url else None

    def enqueue(self, query: str) -> int:
        clean = query.strip()
        if not clean:
            return len(self._queue)
        with self._lock:
            self._queue.append(clean)
            return len(self._queue)

    def pop_queued(self) -> Optional[str]:
        with self._lock:
            return self._queue.popleft() if self._queue else None

    def list_queue(self) -> list[str]:
        with self._lock:
            return list(self._queue)

    def clear_queue(self) -> None:
        with self._lock:
            self._queue.clear()

    def poll_auto_next(self) -> Optional[tuple[bool, str]]:
        """Advance to the next queued song when the current mpv track finishes naturally."""
        with self._lock:
            if (
                self._stream_url is None
                or self._paused
                or self._tts_ducked
                or self._auto_next_busy
                or not self._queue
                or self._proc is None
            ):
                return None
            rc = self._proc.poll()
            if rc is None or rc != 0:
                return None
            next_q = self._queue.popleft()
            self._auto_next_busy = True
        try:
            return self.play(next_q)
        finally:
            with self._lock:
                self._auto_next_busy = False

    def get_stream_info(self, generation: Optional[int] = None) -> Optional[tuple[str, dict[str, str], str, int]]:
        """Return `(url, headers, content_type, generation)` for the active web stream."""
        with self._lock:
            if not self._stream_url:
                return None
            if generation is not None and generation != self._generation:
                return None
            return self._stream_url, dict(self._stream_headers), self._content_type, self._generation

    @staticmethod
    def _ipc_cmd(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
        if not os.path.exists(_IPC_SOCK):
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.35)
                sock.connect(_IPC_SOCK)
                sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                raw = sock.recv(1024).decode("utf-8", errors="ignore").splitlines()[0]
                return json.loads(raw)
        except Exception:
            return None

    def _ensure_proxy_port(self) -> int:
        """Start an internal loopback HTTP Range proxy so mpv avoids ffmpeg 403 errors on CDN URLs."""
        with self._proxy_lock:
            if self._proxy_server is not None and self._proxy_port > 0:
                return self._proxy_port
            player = self

            class _ProxyHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

                def do_GET(self) -> None:  # noqa: N802
                    query = self.path.split("?", 1)[1] if "?" in self.path else ""
                    params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
                    try:
                        gen = int(params["gen"]) if "gen" in params else None
                    except ValueError:
                        gen = None
                    info = player.get_stream_info(gen)
                    if info is None:
                        _send_error_quiet(self, HTTPStatus.NOT_FOUND)
                        return
                    url, headers, content_type, active_gen = info
                    proxy_audio_stream(
                        self,
                        url,
                        headers,
                        content_type,
                        is_active=lambda: player.get_stream_info(active_gen) is not None,
                        no_store=False,
                    )

            ThreadingHTTPServer.allow_reuse_address = True
            srv = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
            self._proxy_server = srv
            self._proxy_port = int(srv.server_address[1])
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            return self._proxy_port

    def _spawn_mpv(
        self,
        stream_url: str,
        volume: int,
        start_s: float = 0.0,
        generation: int = 0,
        headers: Optional[dict[str, str]] = None,
    ) -> Optional[subprocess.Popen[bytes]]:
        if not shutil.which("mpv"):
            return None
        try:
            os.unlink(_IPC_SOCK)
        except OSError:
            pass
        target = stream_url
        if generation > 0 and stream_url.startswith(("http://", "https://")):
            port = self._ensure_proxy_port()
            target = f"http://127.0.0.1:{port}/?gen={generation}"
        cmd = [
            "mpv",
            "--no-video",
            "--no-ytdl",
            "--really-quiet",
            f"--volume={volume}",
            f"--input-ipc-server={_IPC_SOCK}",
        ]
        if start_s > 0.2:
            cmd.append(f"--start={start_s:.2f}")
        if self.alsa_device:
            # The I2S card is clock-locked to 16 kHz stereo S32_LE by the always-on mic;
            # fall back to null output if ALSA is momentarily busy so web/phone streaming stays alive.
            cmd += [
                "--ao=alsa,null",
                f"--audio-device=alsa/{self.alsa_device}",
                "--audio-samplerate=16000",
                "--audio-channels=stereo",
                "--audio-format=s32",
            ]
        cmd.append(target)
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @staticmethod
    def _kill_proc(proc: Optional[subprocess.Popen[bytes]]) -> None:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _capture_pos_and_detach_mpv_locked(self) -> Optional[subprocess.Popen[bytes]]:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            res = self._ipc_cmd({"command": ["get_property", "playback-time"]})
            if isinstance(res, dict) and isinstance(res.get("data"), (int, float)):
                self._paused_pos_s = max(0.0, float(res["data"]))
        self._proc = None
        return proc

    def set_volume(self, volume: int) -> int:
        val = max(0, min(100, int(volume)))
        with self._lock:
            self._volume = val
            running = self._proc is not None and self._proc.poll() is None
        if running:
            self._ipc_cmd({"command": ["set_property", "volume", val]})
        return val

    def adjust_volume(self, delta: int) -> int:
        with self._lock:
            target = self._volume + int(delta)
        return self.set_volume(target)

    def pause(self) -> tuple[bool, str]:
        if not self.is_playing:
            return False, "Nothing is playing right now."
        with self._lock:
            if self._paused:
                return True, "Already paused."
            self._paused = True
            proc = self._capture_pos_and_detach_mpv_locked()
        self._kill_proc(proc)
        return True, "Paused."

    def resume(self) -> tuple[bool, str]:
        with self._lock:
            if not self._stream_url:
                return False, "No song is loaded to resume."
            if not self._paused:
                return True, "Already playing."
            self._paused = False
            url = self._stream_url
            vol = self._volume
            start_s = self._paused_pos_s
            ducked = self._tts_ducked
            proc = None if ducked else self._spawn_mpv(
                url,
                vol,
                start_s=start_s,
                generation=self._generation,
                headers=self._stream_headers,
            )
            self._proc = proc
        return True, "Resuming."

    def duck_for_tts(self, active: bool) -> None:
        """Temporarily free the shared ALSA device while BUMBLE speaks, then resume."""
        proc_to_kill: Optional[subprocess.Popen[bytes]] = None
        with self._lock:
            if active:
                if self._stream_url and not self._paused and not self._tts_ducked:
                    self._tts_ducked = True
                    proc_to_kill = self._capture_pos_and_detach_mpv_locked()
            else:
                if not self._tts_ducked:
                    return
                self._tts_ducked = False
                if self._stream_url and not self._paused and (self._proc is None or self._proc.poll() is not None):
                    self._proc = self._spawn_mpv(
                        self._stream_url,
                        self._volume,
                        start_s=self._paused_pos_s,
                        generation=self._generation,
                        headers=self._stream_headers,
                    )
        if proc_to_kill is not None:
            self._kill_proc(proc_to_kill)

    _BROAD_QUERY_RE = re.compile(
        r"\b(?:sinhala|english|hindi|tamil|chill|lofi|lo-fi|relaxing|happy|sad|party|workout|pop|rock|jazz|acoustic|romantic|hits|playlist|songs?|music|beats?)\b",
        re.I,
    )

    def _pick_varied_video_url(self, yt_bin: str, clean: str, exclude_ids: set[str] | None = None) -> Optional[str]:
        """Pick a fresh non-repeating video from top 6 YouTube search results."""
        try:
            proc = subprocess.run(
                [
                    yt_bin,
                    "--force-ipv4",
                    "--socket-timeout",
                    "10",
                    "--flat-playlist",
                    "--print",
                    "id",
                    "--no-warnings",
                    f"ytsearch6:{clean}",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            ids = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            if not ids:
                return None
            blocked = set(exclude_ids or ())
            with self._lock:
                recent = set(self._recent_ids) | blocked
                last_id = self._recent_ids[-1] if self._recent_ids else None
            fresh = [vid for vid in ids if vid not in recent]
            if not fresh:
                fresh = [vid for vid in ids if vid not in blocked and vid != last_id]
            if not fresh:
                fresh = [vid for vid in ids if vid not in blocked] or ids
            return f"https://www.youtube.com/watch?v={random.choice(fresh)}"
        except Exception as exc:
            print(f"[WARN] Varied music search failed for {clean!r}, falling back to ytsearch1: {exc}")
            return None

    @staticmethod
    def _probe_stream(url: str, headers: dict[str, str]) -> tuple[bool, Optional[str]]:
        """Verify stream URL serves audio bytes over IPv4 (catches 403s before telling the user)."""
        req = urllib.request.Request(url, headers={**headers, "Range": "bytes=0-63"})
        try:
            with urlopen_ipv4(req, timeout=8) as r:
                if r.status in (200, 206):
                    return True, None
                return False, f"HTTP {r.status}"
        except urllib.error.HTTPError as err:
            return False, f"HTTP {err.code}"
        except Exception as exc:
            return False, str(exc)

    def _resolve_target(
        self,
        yt_bin: str,
        target: str,
    ) -> tuple[Optional[tuple[str, str, str, dict[str, str], str]], Optional[str], Optional[str]]:
        """Run yt-dlp on `target`, reject live/HLS manifests, and probe IPv4 playback."""
        proc_out = subprocess.run(
            [
                yt_bin,
                "--force-ipv4",
                "--extractor-retries",
                "2",
                "--socket-timeout",
                "10",
                "--no-playlist",
                "--no-warnings",
                "--match-filter",
                "!is_live",
                "-f",
                "bestaudio[protocol=https][ext=m4a]/bestaudio[protocol=https][ext=webm]/bestaudio[protocol=https]/bestaudio",
                "-j",
                target,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        lines = [ln for ln in proc_out.stdout.splitlines() if ln.strip()]
        if not lines:
            return None, None, "no matching non-live track"
        info = json.loads(lines[0])
        vid = str(info.get("id") or "").strip() or None
        title = str(info.get("title") or target)
        stream_url = str(info.get("url") or "")
        ext = str(info.get("ext") or "m4a").lower()
        proto = str(info.get("protocol") or "").lower()
        raw_hdrs = info.get("http_headers") or {}
        stream_headers = {str(k): str(v) for k, v in raw_hdrs.items()} if isinstance(raw_hdrs, dict) else {}
        content_type = _CONTENT_TYPES.get(ext, "audio/mp4")
        if info.get("is_live") or proto.startswith("m3u8"):
            return None, vid, "live/HLS stream skipped"
        if not stream_url:
            return None, vid, "missing audio stream URL"
        ok, err = self._probe_stream(stream_url, stream_headers)
        if not ok:
            return None, vid, f"stream probe failed ({err})"
        return (title, vid or "", stream_url, stream_headers, content_type), vid, None

    def play(self, query: str) -> tuple[bool, str]:
        """Resolve audio match via yt-dlp (IPv4-probed, varied for broad/repeated queries) and stream via mpv + web proxy."""
        clean = query.strip()
        if not clean:
            return False, "Please tell me which song to play."
        if not self.available:
            return False, "yt-dlp is not installed."

        self.stop()
        with self._lock:
            self._generation += 1
            generation = self._generation
            repeated = clean.lower() in self._recent_queries
        yt_bin = self.yt_dlp_bin if shutil.which(self.yt_dlp_bin) else "yt-dlp"
        is_url = clean.startswith(("http://", "https://"))
        is_broad_or_repeat = (not is_url) and (repeated or bool(self._BROAD_QUERY_RE.search(clean)))

        # Only one yt-dlp lookup at a time; a newer request or stop() supersedes this one
        with self._play_lock:
            if generation != self._generation:
                return False, "Superseded by a newer request."
            if is_url:
                target = clean
            elif is_broad_or_repeat:
                target = self._pick_varied_video_url(yt_bin, clean) or f"ytsearch1:{clean}"
            else:
                target = f"ytsearch1:{clean}"
            try:
                resolved, first_vid, err_reason = self._resolve_target(yt_bin, target)
                if resolved is None and not is_url:
                    print(f"[WARN] Retrying {clean!r} after: {err_reason}")
                    exclude = {first_vid} if first_vid else set()
                    alt = self._pick_varied_video_url(yt_bin, clean, exclude_ids=exclude)
                    if alt and alt != target:
                        resolved, _, err_reason = self._resolve_target(yt_bin, alt)
                if resolved is None:
                    return False, f"Sorry, I could not play {clean} right now ({err_reason})."
                title, vid, stream_url, stream_headers, content_type = resolved
            except subprocess.TimeoutExpired:
                print(f"[WARN] yt-dlp timed out for {clean!r}")
                return False, f"Sorry, {clean} took too long to look up. Please try again."
            except subprocess.CalledProcessError as exc:
                err_line = (exc.stderr or "").strip().splitlines()[-1:] or [f"exit {exc.returncode}"]
                print(f"[WARN] yt-dlp failed for {clean!r}: {err_line[0]}")
                return False, f"Sorry, I could not find {clean} right now."
            except Exception as exc:
                print(f"[WARN] Music lookup failed for {clean!r}: {exc}")
                return False, f"Sorry, I could not play {clean} right now."

            with self._lock:
                if generation != self._generation:
                    return False, "Superseded by a newer request."
                if vid:
                    self._recent_ids.append(vid)
                self._recent_queries.append(clean.lower())
                self._title = title
                self._stream_url = stream_url
                self._stream_headers = stream_headers
                self._content_type = content_type
                self._paused = False
                self._paused_pos_s = 0.0
                self._proc = None if self._tts_ducked else self._spawn_mpv(
                    stream_url,
                    self._volume,
                    start_s=0.0,
                    generation=self._generation,
                    headers=stream_headers,
                )
        return True, title

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            proc = self._proc
            self._proc = None
            self._title = None
            self._stream_url = None
            self._stream_headers = {}
            self._paused = False
            self._tts_ducked = False
            self._paused_pos_s = 0.0
        self._kill_proc(proc)
