"""
Unofficial Wi-Fi Microscope Viewer & MJPEG Bridge for MAXVIEW / Max-See (Joyhonest) devices.
Zero external dependencies (Python standard library only).

Usage:
    python maxview_viewer.py
    python maxview_viewer.py --host 192.168.29.1 --port 8765 --wifi-profile MAXVIEW-XXXXXX

Then open http://127.0.0.1:8765 in your browser (opens automatically),
or use http://127.0.0.1:8765/stream in VLC / OBS Studio.
"""

import argparse
import json
import os
import re
import socket
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_MICROSCOPE_HOST = "192.168.29.1"
MICROSCOPE_CMD_PORT = 20000
LOCAL_UDP_PORT = 10900
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765

HEARTBEAT_INTERVAL = 1.0
STREAM_KEEPALIVE_INTERVAL = 2.0
WIFI_RECONNECT_AFTER = 6.0
WIFI_RECONNECT_COOLDOWN = 12.0

CMD_INIT_1 = b"JHCMD\x10\x00"
CMD_HEARTBEAT = b"JHCMD\x20\x00"
CMD_START = b"JHCMD\xd0\x01"
CMD_STOP = b"JHCMD\xd0\x02"


def detect_windows_wifi_profile():
    """Find a saved Windows Wi-Fi profile matching MAXVIEW / Max-See."""
    if os.name != "nt":
        return ""
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["netsh", "wlan", "show", "profiles"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=flags,
        )
        for line in res.stdout.splitlines():
            m = re.search(r":\s*(.+)$", line)
            if m:
                name = m.group(1).strip()
                if name.lower().startswith(("maxview", "max-see", "maxsee")):
                    return name
    except Exception:
        pass
    return ""


class MicroscopeReceiver:
    def __init__(
        self,
        host=DEFAULT_MICROSCOPE_HOST,
        cmd_port=MICROSCOPE_CMD_PORT,
        local_port=LOCAL_UDP_PORT,
        wifi_profile="",
    ):
        self.host = host
        self.cmd_port = cmd_port
        self.local_port = local_port
        self.wifi_profile = wifi_profile

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._thread = None

        self.latest_frame = None
        self.frame_id = 0
        self.frame_count = 0
        self.dropped_frames = 0
        self.last_frame_time = 0.0
        self.fps = 0.0
        self._fps_times = []
        self._reconnecting = False
        self._last_wifi_reconnect = 0.0
        self._force_rebind = threading.Event()

    def _detect_local_ip(self):
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect((self.host, self.cmd_port))
            local_ip = probe.getsockname()[0]
            probe.close()
            return local_ip
        except OSError:
            return "0.0.0.0"

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def get_frame(self, last_id=0, timeout=1.0):
        with self._cond:
            if self.frame_id == last_id:
                self._cond.wait(timeout=timeout)
            return self.latest_frame, self.frame_id

    def get_status(self):
        with self._lock:
            now = time.time()
            age = (now - self.last_frame_time) if self.last_frame_time > 0 else None
            connected = age is not None and age < 2.5
            return {
                "connected": connected,
                "reconnecting": self._reconnecting,
                "fps": round(self.fps, 1) if connected else 0.0,
                "frame_count": self.frame_count,
                "dropped_frames": self.dropped_frames,
                "last_frame_age": round(age, 2) if age is not None else None,
            }

    def trigger_wifi_reconnect(self, manual=False):
        if os.name != "nt" or not self.wifi_profile:
            return False
        now = time.time()
        with self._lock:
            if self._reconnecting:
                return False
            if not manual and (now - self._last_wifi_reconnect) < WIFI_RECONNECT_COOLDOWN:
                return False
            self._reconnecting = True
            self._last_wifi_reconnect = now

        def _worker():
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(
                    ["netsh", "wlan", "connect", f"name={self.wifi_profile}"],
                    capture_output=True,
                    timeout=6,
                    creationflags=flags,
                )
                time.sleep(1.5)
                self._force_rebind.set()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._reconnecting = False

        threading.Thread(target=_worker, daemon=True).start()
        return True

    def _send_start_sequence(self, sock):
        for cmd in (CMD_INIT_1, CMD_HEARTBEAT, CMD_START, CMD_START):
            try:
                sock.sendto(cmd, (self.host, self.cmd_port))
            except OSError:
                pass
            time.sleep(0.05)

    def _run(self):
        while not self._stop_event.is_set():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
            except OSError:
                pass

            local_ip = self._detect_local_ip()
            try:
                sock.bind((local_ip, self.local_port))
            except OSError:
                try:
                    sock.bind(("0.0.0.0", self.local_port))
                except OSError as e:
                    print(f"[Microscope] Could not bind UDP port {self.local_port}: {e}")
                    sock.close()
                    time.sleep(1.5)
                    continue

            sock.settimeout(0.4)
            self._send_start_sequence(sock)

            frames = {}
            last_heartbeat = time.time()
            last_stream_keepalive = time.time()
            last_packet_time = time.time()
            last_retry_time = time.time()
            self._force_rebind.clear()

            try:
                while not self._stop_event.is_set():
                    if self._force_rebind.is_set():
                        break

                    now = time.time()
                    if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                        try:
                            sock.sendto(CMD_HEARTBEAT, (self.host, self.cmd_port))
                        except OSError:
                            self.trigger_wifi_reconnect()
                            break
                        last_heartbeat = now

                    if now - last_stream_keepalive >= STREAM_KEEPALIVE_INTERVAL:
                        try:
                            sock.sendto(CMD_START, (self.host, self.cmd_port))
                        except OSError:
                            self.trigger_wifi_reconnect()
                            break
                        last_stream_keepalive = now

                    silence = now - last_packet_time
                    if silence >= WIFI_RECONNECT_AFTER:
                        self.trigger_wifi_reconnect()
                    if silence >= 2.0 and (now - last_retry_time) >= 2.0:
                        self._send_start_sequence(sock)
                        last_retry_time = time.time()

                    try:
                        data, _ = sock.recvfrom(65535)
                    except socket.timeout:
                        continue
                    except OSError:
                        break

                    last_packet_time = time.time()
                    if len(data) < 10:
                        continue

                    fid = int.from_bytes(data[0:2], "little")
                    total = data[2]
                    idx = data[3]
                    if total == 0 or idx >= total:
                        continue

                    buf = frames.setdefault(fid, {})
                    buf[idx] = data[8:]

                    # Keep buffer map bounded and count incomplete evicted frames
                    if len(frames) > 4:
                        oldest = sorted(frames.keys())[0]
                        if oldest != fid:
                            frames.pop(oldest, None)
                            with self._lock:
                                self.dropped_frames += 1

                    if len(buf) == total:
                        raw = b"".join(buf[i] for i in range(total))
                        frames.pop(fid, None)
                        soi = raw.find(b"\xff\xd8")
                        eoi = raw.rfind(b"\xff\xd9")
                        if soi != -1 and eoi != -1 and eoi > soi:
                            jpeg = raw[soi : eoi + 2]
                            now = time.time()
                            with self._cond:
                                self.latest_frame = jpeg
                                self.frame_id += 1
                                self.frame_count += 1
                                self.last_frame_time = now
                                self._fps_times.append(now)
                                cutoff = now - 2.0
                                self._fps_times = [t for t in self._fps_times if t >= cutoff]
                                if len(self._fps_times) >= 2:
                                    dt = self._fps_times[-1] - self._fps_times[0]
                                    self.fps = (len(self._fps_times) - 1) / dt if dt > 0 else 0.0
                                self._cond.notify_all()
            finally:
                try:
                    sock.sendto(CMD_STOP, (self.host, self.cmd_port))
                except OSError:
                    pass
                sock.close()

            if not self._stop_event.is_set():
                time.sleep(1.0)


def render_html(http_host, http_port):
    base = f"http://{http_host}:{http_port}"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MAXVIEW Microscope Viewer</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #111317;
    color: #e6e8ec;
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
  }}
  header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 16px;
    background: #1a1d24;
    border-bottom: 1px solid #2a2f3a;
    flex-wrap: wrap;
  }}
  .title {{
    display: flex;
    align-items: center;
    gap: 10px;
    font-weight: 600;
    font-size: 15px;
  }}
  .badge {{
    font-size: 12px;
    padding: 3px 9px;
    border-radius: 999px;
    background: #2b303b;
    color: #9aa4b2;
  }}
  .badge.ok {{ background: #143625; color: #4ade80; }}
  .badge.err {{ background: #3b1919; color: #f87171; }}
  .controls {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  button {{
    background: #262b36;
    color: #e6e8ec;
    border: 1px solid #384050;
    border-radius: 6px;
    padding: 6px 11px;
    font-size: 13px;
    cursor: pointer;
  }}
  button:hover {{ background: #323948; }}
  button.primary {{ background: #2563eb; border-color: #3b82f6; }}
  button.primary:hover {{ background: #1d4ed8; }}
  .zoom-label {{
    font-size: 13px;
    color: #9aa4b2;
    min-width: 42px;
    text-align: center;
  }}
  main {{
    flex: 1;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    position: relative;
    background: #0b0d10;
  }}
  #stream {{
    max-width: 100%;
    max-height: 100%;
    object-fit: contain;
    transition: transform 0.12s ease-out;
    user-select: none;
  }}
  footer {{
    padding: 6px 16px;
    font-size: 12px;
    color: #7c8594;
    background: #161920;
    border-top: 1px solid #242933;
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 8px;
  }}
  code {{
    background: #222732;
    padding: 1px 5px;
    border-radius: 4px;
    color: #cbd5e1;
  }}
</style>
</head>
<body>
  <header>
    <div class="title">
      <span>MAXVIEW Microscope</span>
      <span id="statusBadge" class="badge">Connecting...</span>
      <span id="fpsBadge" class="badge">0 fps</span>
      <span id="dropBadge" class="badge">Drops: 0</span>
    </div>
    <div class="controls">
      <button onclick="changeZoom(-0.25)">-</button>
      <span id="zoomVal" class="zoom-label">1.0x</span>
      <button onclick="changeZoom(0.25)">+</button>
      <button onclick="rotateImg()">Rotate 90&deg;</button>
      <button onclick="toggleFlipH()">Flip H</button>
      <button onclick="toggleFlipV()">Flip V</button>
      <button onclick="resetView()">Reset</button>
      <button onclick="reconnectWifi()">Reconnect Wi-Fi</button>
      <button class="primary" onclick="takeSnapshot()">Save Photo</button>
      <button onclick="toggleFullscreen()">Fullscreen</button>
    </div>
  </header>
  <main id="stage">
    <img id="stream" src="/stream" alt="Microscope Live Stream">
  </main>
  <footer>
    <span>MJPEG Stream (VLC / OBS): <code>{base}/stream</code></span>
    <span>Snapshot: <code>{base}/snapshot.jpg</code></span>
  </footer>
<script>
  let zoom = 1.0, rot = 0, flipH = 1, flipV = 1;
  const img = document.getElementById('stream');
  const stage = document.getElementById('stage');

  function applyTransform() {{
    img.style.transform = `scale(${{zoom * flipH}}, ${{zoom * flipV}}) rotate(${{rot}}deg)`;
    document.getElementById('zoomVal').textContent = zoom.toFixed(2).replace(/\\.00$/, '.0') + 'x';
  }}
  function changeZoom(delta) {{
    zoom = Math.max(0.5, Math.min(5.0, zoom + delta));
    applyTransform();
  }}
  function rotateImg() {{ rot = (rot + 90) % 360; applyTransform(); }}
  function toggleFlipH() {{ flipH *= -1; applyTransform(); }}
  function toggleFlipV() {{ flipV *= -1; applyTransform(); }}
  function resetView() {{ zoom = 1.0; rot = 0; flipH = 1; flipV = 1; applyTransform(); }}

  stage.addEventListener('wheel', (e) => {{
    e.preventDefault();
    changeZoom(e.deltaY < 0 ? 0.2 : -0.2);
  }}, {{ passive: false }});

  function toggleFullscreen() {{
    if (!document.fullscreenElement) stage.requestFullscreen();
    else document.exitFullscreen();
  }}

  function takeSnapshot() {{
    const a = document.createElement('a');
    const ts = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
    a.href = '/snapshot.jpg?t=' + Date.now();
    a.download = 'microscope-' + ts + '.jpg';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }}

  async function reconnectWifi() {{
    const sb = document.getElementById('statusBadge');
    sb.textContent = 'Reconnecting Wi-Fi...';
    sb.className = 'badge';
    try {{
      await fetch('/reconnect', {{ method: 'POST' }});
    }} catch {{}}
  }}

  async function pollStatus() {{
    try {{
      const r = await fetch('/status');
      const s = await r.json();
      const sb = document.getElementById('statusBadge');
      const fb = document.getElementById('fpsBadge');
      const db = document.getElementById('dropBadge');
      if (s.connected) {{
        sb.textContent = 'Connected';
        sb.className = 'badge ok';
      }} else if (s.reconnecting) {{
        sb.textContent = 'Reconnecting Wi-Fi...';
        sb.className = 'badge';
      }} else {{
        sb.textContent = 'No Signal';
        sb.className = 'badge err';
      }}
      fb.textContent = s.fps.toFixed(1) + ' fps';
      db.textContent = 'Drops: ' + (s.dropped_frames || 0);
    }} catch {{}}
  }}
  setInterval(pollStatus, 1000);
  pollStatus();
</script>
</body>
</html>
"""


def make_handler(receiver: MicroscopeReceiver, html_page: str):
    html_bytes = html_page.encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path == "/reconnect":
                started = receiver.trigger_wifi_reconnect(manual=True)
                body = json.dumps({"started": started}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/" or path == "/index.html":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
            elif path == "/status":
                body = json.dumps(receiver.get_status()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/snapshot.jpg":
                frame, _ = receiver.get_frame(0, timeout=1.5)
                if not frame:
                    self.send_error(503, "No frame available yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(frame)))
                self.end_headers()
                self.wfile.write(frame)
            elif path == "/stream":
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                self.send_response(200)
                self.send_header("Cache-Control", "no-cache, private")
                self.send_header("Pragma", "no-cache")
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                last_id = 0
                try:
                    while True:
                        frame, fid = receiver.get_frame(last_id, timeout=1.0)
                        if not frame or fid == last_id:
                            continue
                        last_id = fid
                        header = (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                        )
                        self.wfile.write(header)
                        self.wfile.write(frame)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
            else:
                self.send_error(404)

    return Handler


def main():
    parser = argparse.ArgumentParser(
        description="Unofficial Web Viewer & MJPEG Bridge for MAXVIEW / Max-See Wi-Fi Microscopes"
    )
    parser.add_argument("--host", default=DEFAULT_MICROSCOPE_HOST, help="Microscope IP (default: 192.168.29.1)")
    parser.add_argument("--http-host", default=DEFAULT_HTTP_HOST, help="Local HTTP bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_HTTP_PORT, help="Local HTTP port (default: 8765)")
    parser.add_argument(
        "--wifi-profile",
        default=os.environ.get("MAXVIEW_WIFI_PROFILE", ""),
        help="Optional Windows Wi-Fi profile name for auto-reconnect (auto-detected if omitted)",
    )
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open the browser")
    args = parser.parse_args()

    wifi_profile = args.wifi_profile or detect_windows_wifi_profile()

    receiver = MicroscopeReceiver(host=args.host, wifi_profile=wifi_profile)
    receiver.start()

    html_page = render_html(args.http_host, args.port)
    server = ThreadingHTTPServer((args.http_host, args.port), make_handler(receiver, html_page))
    url = f"http://{args.http_host}:{args.port}"
    print(f"MAXVIEW Viewer running at {url}")
    print(f"MJPEG Stream (VLC / OBS): {url}/stream")
    if wifi_profile:
        print(f"Windows Wi-Fi profile for reconnect: {wifi_profile}")
    print("Press Ctrl+C to stop...")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping viewer...")
    finally:
        server.shutdown()
        server.server_close()
        receiver.stop()


if __name__ == "__main__":
    main()
