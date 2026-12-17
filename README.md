# MAXVIEW / Max-See Wi-Fi Microscope Viewer

An unofficial, zero-dependency Python web viewer and local MJPEG bridge for **MAXVIEW**, **Max-See**, and compatible Joyhonest-based Wi-Fi digital microscopes (`192.168.29.1`).

Many of these affordable Wi-Fi microscopes only ship with Android/iOS companion apps and only work as a UVC webcam on Windows over USB. This tool talks directly to the microscope's proprietary `JHCMD` UDP protocol and exposes a clean local web viewer plus a standard MJPEG stream for **OBS Studio** and **VLC**.

## Features

- **Zero external dependencies** — pure Python 3 standard library (`socket`, `threading`, `http.server`)
- **Built-in Dark-Mode Web Viewer** (`http://127.0.0.1:8765`):
  - Mouse-wheel & button digital zoom (`0.5x` – `5.0x`)
  - Rotate (`90°` steps), Flip Horizontal / Vertical, Fullscreen
  - One-click **Save Photo** (timestamped JPEG snapshot)
  - Live connection status, FPS, and dropped-frame counter
- **Standard MJPEG Stream** (`http://127.0.0.1:8765/stream`) — works directly in **OBS Studio** (Browser or Media Source) and **VLC**
- **Reliable Stream Keepalive** — sends both `JHCMD\x20\x00` heartbeat and `JHCMD\xd0\x01` stream keepalive every 2 seconds to prevent the ~8-second firmware stream timeout
- **Low-Latency Delivery** — 2 MB UDP receive buffer and `TCP_NODELAY` on the local HTTP stream

## Quick Start

1. Connect your PC's Wi-Fi to your microscope's hotspot (e.g. `MAXVIEW-XXXXXX`, IP `192.168.29.1`).
2. Run:
   ```bash
   python maxview_viewer.py
   ```
   *(On Windows, you can also double-click `start_maxview.bat`.)*
3. Your browser opens automatically at `http://127.0.0.1:8765`.

### CLI Options

```bash
python maxview_viewer.py --host 192.168.29.1 --port 8765 --no-browser
```

- `--host` — Microscope IP address (default: `192.168.29.1`)
- `--http-host` — Local HTTP bind address (default: `127.0.0.1`)
- `--port` — Local HTTP port (default: `8765`)
- `--wifi-profile` — Optional Windows Wi-Fi profile name for the *Reconnect Wi-Fi* button (auto-detected if omitted)
- `--no-browser` — Do not auto-open the browser on startup

---

## Known Hardware Issue: Intel Wi-Fi 6 (AX200 / AX210) Incompatibility

> **Important:** If your PC uses an **Intel Wi-Fi 6 AX200** (and likely similar Intel AX-series cards) with recent Windows drivers, the Wi-Fi connection to these inexpensive 2.4 GHz embedded RTOS hotspots frequently drops after 5–45 seconds under video load (`Event ID 8003: The network was disconnected by the driver` in Windows `WLAN-AutoConfig/Operational`).

- **Why:** Intel's Wi-Fi 6 firmware enforces strict 802.11 management/beacon timing that cheap embedded APs often violate under continuous UDP bursts (~320 packets/s). Disabling `802.11n/ac/ax`, setting `20 MHz`, `No SMPS`, `U-APSD Disabled`, and `CTS-to-self` may stabilize the idle link, but the link can still drop once video streaming starts.
- **Workaround (tested & rock-solid):** Use an inexpensive **Realtek USB Wi-Fi dongle** (e.g., RTL8811CU / RTL8188) instead of the Intel AX200. With a Realtek USB adapter, the stream runs continuously with **0 dropped frames**.

---

## Keeping Ethernet Internet Active on Windows (Dual-Interface Routing Fix)

When you connect to the microscope's Wi-Fi (`192.168.29.x`), its DHCP server advertises `192.168.29.1` as a Default Gateway with `RouteMetric = 0`. If your Ethernet adapter uses a static IP (`RouteMetric = 256`), Windows will route all internet traffic through the microscope and you will lose internet access.

To fix this permanently, run PowerShell **as Administrator** and raise the Wi-Fi interface metric above Ethernet:

```powershell
Set-NetIPInterface -InterfaceAlias "Ethernet" -AddressFamily IPv4 -InterfaceMetric 10
Set-NetIPInterface -InterfaceAlias "WLAN" -AddressFamily IPv4 -InterfaceMetric 500
# If using a second USB Wi-Fi adapter (e.g. "WLAN 2"):
Set-NetIPInterface -InterfaceAlias "WLAN 2" -AddressFamily IPv4 -InterfaceMetric 500
```

Now all internet traffic and DNS stay on Ethernet, while `192.168.29.0/24` routes cleanly to the microscope.

---

## Protocol Notes

Based on the publicly documented Joyhonest / Max-See UDP protocol (credit to [czietz/wifimicroscope](https://github.com/czietz/wifimicroscope)):
- **Control:** UDP `192.168.29.1:20000` (`JHCMD\x10\x00`, `JHCMD\x20\x00`, `JHCMD\xd0\x01`, `JHCMD\xd0\x02`)
- **Video:** Segmented standard 1280×720 JPEG frames received on local UDP port `10900` (8-byte packet header: 2-byte LE frame ID, 1-byte total packets, 1-byte packet index, 4-byte flags)

## License

MIT License — see [LICENSE](LICENSE). This project is an independent, unofficial open-source tool and is not affiliated with any hardware manufacturer.
