#!/usr/bin/env python3
"""Termux Live Viewer for ESP8266 Standard Wi-Fi AP Scans & RSSI Telemetry.

Listens on UDP port 9876 for JSON telemetry emitted by `esp_wifi_scanner.ino`
(or `esp_motion_sense.ino`) and renders a real-time terminal view inside Termux:
  - Live AP Table: BSSID, SSID, Channel, Power (dBm), ΔdB, Encryption
  - Live Connected-Link RSSI sparkline & wave-disturbance indicator

Usage inside Termux:
  python /sdcard/Download/esp_termux_viewer.py
  python /sdcard/Download/esp_termux_viewer.py --port 9876
"""

from __future__ import annotations

import argparse
import collections
import json
import socket
import sys
import time
from datetime import datetime

SPARK = "▁▂▃▄▅▆▇█"


def sparkline(vals: list[float]) -> str:
    if not vals:
        return ""
    lo = min(vals)
    hi = max(vals)
    span = max(4.0, hi - lo)
    out = []
    for v in vals:
        idx = int(((v - lo) / span) * (len(SPARK) - 1))
        idx = max(0, min(len(SPARK) - 1, idx))
        out.append(SPARK[idx])
    return "".join(out)


def render(aps: dict[str, dict], prev_rssi: dict[str, int], rssi_hist: collections.deque, last_node: str, last_ip: str, pkt_count: int) -> None:
    now_s = datetime.now().strftime("%H:%M:%S")
    lines = ["\033[2J\033[H"]
    lines.append(f"ESP8266 Live Wi-Fi Scanner & RSSI Monitor (Termux)  |  {now_s}")
    lines.append(f"Node: {last_node or 'waiting...'} ({last_ip or 'UDP :9876'})  |  Packets: {pkt_count}")
    lines.append("=" * 78)

    if rssi_hist:
        vals = list(rssi_hist)
        cur = vals[-1]
        base = sum(vals) / len(vals)
        delta = cur - base
        flag = "  [!! WAVE DISTURBANCE !!]" if abs(delta) >= 3.0 else ""
        lines.append(f"Link RSSI: {cur:>4.0f} dBm (avg {base:.1f}, Δ {delta:+.1f} dB){flag}")
        lines.append(f"Wave     : {sparkline(vals[-56:])}")
        lines.append("-" * 78)

    rows = sorted(aps.values(), key=lambda x: (-x["rssi"], x["ssid"], x["bssid"]))
    lines.append(f"{'BSSID':19s} {'SSID':24s} {'CH':>3s} {'POWER':>8s} {'ΔdB':>5s} {'ENCRYPTION':14s}")
    lines.append("-" * 78)
    if not rows:
        lines.append("Waiting for ESP8266 WiFi.scanNetworks() packets on UDP :9876...")
    else:
        for ap in rows[:24]:
            b = ap["bssid"]
            r = ap["rssi"]
            d = r - prev_rssi[b] if b in prev_rssi else 0
            ds = f"{d:+d}" if b in prev_rssi else "new"
            lines.append(
                f"{b:19s} {ap['ssid'][:24]:24s} {ap['ch']:>3d} {r:>5d} dBm {ds:>5s} {ap['enc'][:14]:14s}"
            )
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="Termux Live ESP8266 Wi-Fi AP & RSSI Viewer")
    parser.add_argument("--port", type=int, default=9876, help="UDP port to listen on (default: 9876)")
    args = parser.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except OSError:
        pass
    sock.bind(("0.0.0.0", args.port))
    sock.settimeout(0.5)

    aps: dict[str, dict] = {}
    staging: dict[str, dict] = {}
    prev_rssi: dict[str, int] = {}
    rssi_hist: collections.deque[float] = collections.deque(maxlen=60)
    last_node = ""
    last_ip = ""
    pkt_count = 0
    last_draw = 0.0

    render(aps, prev_rssi, rssi_hist, last_node, last_ip, pkt_count)

    try:
        while True:
            try:
                raw, addr = sock.recvfrom(2048)
            except socket.timeout:
                if time.monotonic() - last_draw >= 1.5:
                    render(aps, prev_rssi, rssi_hist, last_node, last_ip, pkt_count)
                    last_draw = time.monotonic()
                continue

            pkt_count += 1
            last_ip = addr[0]
            try:
                msg = json.loads(raw.decode("utf-8", "replace").strip())
            except Exception:
                continue

            last_node = str(msg.get("node") or last_node or "esp8266")
            mtype = msg.get("type", "rssi")

            if mtype == "scan_begin":
                staging = {}
            elif mtype == "ap":
                b = str(msg.get("bssid", "")).lower()
                if b:
                    staging[b] = {
                        "bssid": b,
                        "ssid": str(msg.get("ssid") or "<hidden>"),
                        "ch": int(msg.get("ch") or 0),
                        "rssi": int(msg.get("rssi") or -100),
                        "enc": str(msg.get("enc") or "UNKNOWN"),
                    }
            elif mtype == "scan_end":
                if aps:
                    prev_rssi = {k: v["rssi"] for k, v in aps.items()}
                aps = dict(staging)
                render(aps, prev_rssi, rssi_hist, last_node, last_ip, pkt_count)
                last_draw = time.monotonic()
            elif mtype == "rssi" and "rssi" in msg:
                rssi_hist.append(float(msg["rssi"]))
                if time.monotonic() - last_draw >= 0.25:
                    render(aps, prev_rssi, rssi_hist, last_node, last_ip, pkt_count)
                    last_draw = time.monotonic()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        sock.close()


if __name__ == "__main__":
    main()
