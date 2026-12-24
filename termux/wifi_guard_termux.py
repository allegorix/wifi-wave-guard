#!/usr/bin/env python3
"""Step 1 (Termux Edition) — Defensive Wi-Fi AP Scanner & Baseline Anomaly Monitor.

Runs directly inside Termux on Android using standard OS Wi-Fi APIs (no monitor
mode, no raw packet sniffing, no Kali NetHunter):
  - Primary source: `termux-wifi-scaninfo` (from Termux:API)
  - Optional source: ESP8266 `WiFi.scanNetworks()` UDP telemetry on port 9876
    (`--source esp8266`) or Android `cmd wifi list-scan-results` (`--source cmd`)

Displays live BSSID, SSID, Band, Channel, Power (dBm), ΔdB, Encryption, and
defensive baseline status (TRUSTED / OBSERVED / ALERT for unauthorized BSSID,
encryption downgrade, or lookalike SSID).

Usage in Termux:
  python /sdcard/Download/wifi_guard_termux.py --enroll     # Trust your current Wi-Fi APs
  python /sdcard/Download/wifi_guard_termux.py              # Start live defensive scanner
  python /sdcard/Download/wifi_guard_termux.py --once       # Single scan test
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path.home() / "wifi-guard"
TRUSTED_FILE = BASE_DIR / "trusted_aps.json"
SCANS_LOG = BASE_DIR / "scans.jsonl"
ALERTS_LOG = BASE_DIR / "alerts.jsonl"

CMD_WIFI_RE = re.compile(
    r"^\s*([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\s+"
    r"(\d+)\s+(-?\d+)\s+([><]?\d+(?:\.\d+)?)\s+(.*?)\s+(\[.*\])\s*$"
)

ENC_RANK = {
    "OPEN": 0,
    "WEP": 1,
    "WPA-PSK": 2,
    "WPA/WPA2-PSK": 3,
    "WPA2-PSK": 4,
    "WPA2/WPA3": 5,
    "WPA3-SAE": 6,
    "WPA2-Enterprise": 5,
    "WPA3-Enterprise": 6,
    "OWE": 4,
}


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def freq_to_ch_band(freq_mhz: int) -> tuple[int, str]:
    if 2412 <= freq_mhz <= 2472:
        return (freq_mhz - 2407) // 5, "2.4G"
    if freq_mhz == 2484:
        return 14, "2.4G"
    if 5000 <= freq_mhz <= 5895:
        return (freq_mhz - 5000) // 5, "5G"
    if 5955 <= freq_mhz <= 7115:
        return (freq_mhz - 5950) // 5, "6G"
    return 0, "?"


def parse_capabilities(flags: str) -> str:
    if not flags:
        return "UNKNOWN"
    u = flags.upper()
    has_sae = "SAE" in u
    has_wpa2 = "WPA2-" in u or "RSN-" in u
    has_wpa1 = "WPA-PSK" in u or "WPA-EAP" in u
    has_eap = "EAP" in u
    if has_eap:
        return "WPA3-Enterprise" if ("SUITE_B" in u or has_sae) else "WPA2-Enterprise"
    if has_sae and "PSK" in u:
        return "WPA2/WPA3"
    if has_sae:
        return "WPA3-SAE"
    if has_wpa1 and has_wpa2:
        return "WPA/WPA2-PSK"
    if has_wpa2:
        return "WPA2-PSK"
    if has_wpa1:
        return "WPA-PSK"
    if "OWE" in u:
        return "OWE"
    if "WEP" in u:
        return "WEP"
    return "OPEN"


def edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if abs(len(a) - len(b)) > 3:
        return 99
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1]


def parse_termux_scaninfo(raw_json: str) -> list[dict[str, Any]]:
    rows = json.loads(raw_json)
    if not isinstance(rows, list):
        return []
    aps = []
    for r in rows:
        bssid = str(r.get("bssid") or "").strip().lower()
        if not bssid:
            continue
        freq = int(r.get("frequency_mhz") or 0)
        ch, band = freq_to_ch_band(freq)
        rssi = int(r.get("rssi") if r.get("rssi") is not None else -100)
        ssid = str(r.get("ssid") or "").strip() or "<hidden>"
        caps = str(r.get("capabilities") or "")
        enc = parse_capabilities(caps) if caps else "N/A (API)"
        aps.append(
            {
                "bssid": bssid,
                "ssid": ssid,
                "freq_mhz": freq,
                "channel": ch,
                "band": band,
                "power_dbm": rssi,
                "encryption": enc,
            }
        )
    aps.sort(key=lambda a: (-a["power_dbm"], a["ssid"], a["bssid"]))
    return aps


def parse_cmd_wifi(text: str) -> list[dict[str, Any]]:
    aps = []
    for line in text.splitlines():
        m = CMD_WIFI_RE.match(line)
        if not m:
            continue
        bssid = m.group(1).lower()
        freq = int(m.group(2))
        rssi = int(m.group(3))
        ssid = m.group(5).strip() or "<hidden>"
        flags = m.group(6).strip()
        ch, band = freq_to_ch_band(freq)
        aps.append(
            {
                "bssid": bssid,
                "ssid": ssid,
                "freq_mhz": freq,
                "channel": ch,
                "band": band,
                "power_dbm": rssi,
                "encryption": parse_capabilities(flags),
            }
        )
    aps.sort(key=lambda a: (-a["power_dbm"], a["ssid"], a["bssid"]))
    return aps


def scan_via_termux_api() -> list[dict[str, Any]]:
    res = subprocess.run(["termux-wifi-scaninfo"], capture_output=True, text=True, timeout=12)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "termux-wifi-scaninfo failed (install pkg termux-api + grant Location)")
    return parse_termux_scaninfo(res.stdout)


def scan_via_cmd_wifi() -> list[dict[str, Any]]:
    subprocess.run(["cmd", "wifi", "start-scan"], capture_output=True, text=True, timeout=6)
    time.sleep(2.0)
    res = subprocess.run(["cmd", "wifi", "list-scan-results"], capture_output=True, text=True, timeout=8, check=True)
    return parse_cmd_wifi(res.stdout)


def scan_via_esp8266_udp(port: int, wait_s: float = 4.5) -> list[dict[str, Any]]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except OSError:
        pass
    sock.bind(("0.0.0.0", port))
    sock.settimeout(0.5)
    aps: dict[str, dict[str, Any]] = {}
    deadline = time.monotonic() + wait_s
    try:
        while time.monotonic() < deadline:
            try:
                raw, _ = sock.recvfrom(2048)
            except socket.timeout:
                continue
            try:
                msg = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                continue
            if msg.get("type") == "ap" and msg.get("bssid"):
                b = str(msg["bssid"]).lower()
                ch = int(msg.get("ch") or 0)
                aps[b] = {
                    "bssid": b,
                    "ssid": str(msg.get("ssid") or "<hidden>"),
                    "freq_mhz": 2407 + ch * 5 if 1 <= ch <= 13 else 0,
                    "channel": ch,
                    "band": "2.4G",
                    "power_dbm": int(msg.get("rssi") or -100),
                    "encryption": str(msg.get("enc") or "UNKNOWN"),
                }
            elif msg.get("type") == "scan_end" and aps:
                break
    finally:
        sock.close()
    return sorted(aps.values(), key=lambda a: (-a["power_dbm"], a["ssid"], a["bssid"]))


def load_trusted() -> dict[str, Any]:
    if not TRUSTED_FILE.exists():
        return {"trusted_ssids": {}, "updated_utc": None}
    try:
        return json.loads(TRUSTED_FILE.read_text("utf-8"))
    except Exception:
        return {"trusted_ssids": {}, "updated_utc": None}


def enroll_trusted(aps: list[dict[str, Any]], ssid_filter: str | None = None) -> dict[str, Any]:
    data = load_trusted()
    ssids = data.setdefault("trusted_ssids", {})
    enrolled = 0
    for ap in aps:
        ssid = ap["ssid"]
        if ssid == "<hidden>":
            continue
        if ssid_filter and ssid.lower() != ssid_filter.lower():
            continue
        entry = ssids.setdefault(ssid, {"bssids": [], "min_encryption": ap["encryption"], "channels": []})
        if ap["bssid"] not in entry["bssids"]:
            entry["bssids"].append(ap["bssid"])
            enrolled += 1
        if ap["channel"] and ap["channel"] not in entry["channels"]:
            entry["channels"].append(ap["channel"])
        if ENC_RANK.get(ap["encryption"], -1) > ENC_RANK.get(entry.get("min_encryption", ""), -1):
            entry["min_encryption"] = ap["encryption"]
    data["updated_utc"] = utc_iso()
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    TRUSTED_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return {"enrolled_bssids": enrolled, "trusted_ssids": list(ssids.keys()), "path": str(TRUSTED_FILE)}


def evaluate_baseline(aps: list[dict[str, Any]], trusted: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Check visible APs against trusted allowlist for unauthorized BSSID, downgrade, or lookalike SSID."""
    ssids = trusted.get("trusted_ssids") or {}
    alerts: list[dict[str, Any]] = []
    annotated: list[dict[str, Any]] = []

    for ap in aps:
        item = dict(ap)
        ssid = ap["ssid"]
        bssid = ap["bssid"]
        enc = ap["encryption"]
        status = "OBSERVED"
        reasons: list[str] = []

        if ssid in ssids:
            pol = ssids[ssid]
            if bssid in pol.get("bssids", []):
                status = "TRUSTED"
            else:
                status = "ALERT:ROGUE_BSSID"
                reasons.append(f"Unauthorized BSSID {bssid} broadcasting trusted SSID '{ssid}'")

            # Encryption downgrade check (only when encryption info is available)
            req_enc = pol.get("min_encryption", "")
            if enc in ENC_RANK and req_enc in ENC_RANK and ENC_RANK[enc] < ENC_RANK[req_enc]:
                status = "ALERT:DOWNGRADE"
                reasons.append(f"Security downgrade on '{ssid}': saw {enc}, policy requires >= {req_enc}")
        elif ssid != "<hidden>":
            # Lookalike / typosquatting check against trusted SSIDs
            for t_ssid in ssids:
                if ssid.strip().lower() == t_ssid.strip().lower() and ssid != t_ssid:
                    status = "ALERT:LOOKALIKE"
                    reasons.append(f"Confusable SSID '{ssid}' mimics trusted '{t_ssid}'")
                    break
                if len(t_ssid) >= 5 and edit_distance(ssid.lower(), t_ssid.lower()) <= 2:
                    status = "ALERT:LOOKALIKE"
                    reasons.append(f"Lookalike SSID '{ssid}' closely matches trusted '{t_ssid}'")
                    break

        item["status"] = status
        annotated.append(item)
        if reasons:
            alerts.append(
                {
                    "timestamp_utc": utc_iso(),
                    "severity": "CRITICAL" if "DOWNGRADE" in status else "HIGH",
                    "status": status,
                    "bssid": bssid,
                    "ssid": ssid,
                    "channel": ap["channel"],
                    "power_dbm": ap["power_dbm"],
                    "encryption": enc,
                    "reasons": reasons,
                }
            )
    return annotated, alerts


def render_cli(aps: list[dict[str, Any]], alerts: list[dict[str, Any]], prev: dict[str, int], source: str, scan_no: int, clear: bool) -> None:
    now_s = datetime.now().strftime("%H:%M:%S")
    if clear:
        sys.stdout.write("\033[2J\033[H")
    banner = f"\033[91m[!! {len(alerts)} ANOMALY ALERT(S) !!]\033[0m" if alerts else "\033[92m[BASELINE OK]\033[0m"
    print(f"Wi-Fi Guard (Termux Step 1)  |  Scan #{scan_no} @ {now_s}  |  Source: {source}  {banner}")
    print("=" * 86)
    print(f"{'BSSID':18s} {'SSID':21s} {'BAND':4s} {'CH':>3s} {'PWR':>7s} {'ΔdB':>4s} {'ENCRYPTION':13s} {'STATUS'}")
    print("-" * 86)
    if not aps:
        print("No APs returned yet. Ensure Location is ON for termux-wifi-scaninfo, or use --source esp8266.")
    for ap in aps:
        b = ap["bssid"]
        p = ap["power_dbm"]
        d = p - prev[b] if b in prev else 0
        ds = f"{d:+d}" if b in prev else "new"
        st = ap["status"]
        if st.startswith("ALERT"):
            st_disp = f"\033[91m{st}\033[0m"
        elif st == "TRUSTED":
            st_disp = f"\033[92m{st}\033[0m"
        else:
            st_disp = st
        print(
            f"{b:18s} {ap['ssid'][:21]:21s} {ap['band']:4s} {ap['channel']:>3d} "
            f"{p:>4d}dBm {ds:>4s} {ap['encryption'][:13]:13s} {st_disp}"
        )
    if alerts:
        print("-" * 86)
        for al in alerts:
            print(f"\033[91m[{al['severity']}]\033[0m {'; '.join(al['reasons'])} ({al['power_dbm']} dBm, ch {al['channel']})")
    sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="Termux Step 1: Defensive Wi-Fi AP Scanner & Baseline Monitor")
    parser.add_argument("--source", choices=["auto", "termux", "esp8266", "cmd"], default="auto")
    parser.add_argument("--udp-port", type=int, default=9876, help="UDP port when using --source esp8266")
    parser.add_argument("--interval", type=float, default=4.0, help="Seconds between scans (default: 4.0)")
    parser.add_argument("--once", action="store_true", help="Run one scan and exit")
    parser.add_argument("--enroll", action="store_true", help="Enroll currently visible APs into trusted_aps.json")
    parser.add_argument("--ssid", default="", help="With --enroll, trust only this specific SSID")
    args = parser.parse_args()

    source = args.source
    if source == "auto":
        if shutil.which("termux-wifi-scaninfo"):
            source = "termux"
        elif shutil.which("cmd"):
            source = "cmd"
        else:
            source = "esp8266"

    BASE_DIR.mkdir(parents=True, exist_ok=True)
    prev_rssi: dict[str, int] = {}
    scan_no = 0

    try:
        while True:
            scan_no += 1
            t0 = time.monotonic()
            if source == "termux":
                aps = scan_via_termux_api()
            elif source == "cmd":
                aps = scan_via_cmd_wifi()
            else:
                aps = scan_via_esp8266_udp(args.udp_port)

            if args.enroll:
                info = enroll_trusted(aps, ssid_filter=args.ssid or None)
                print(f"Enrolled {info['enrolled_bssids']} BSSID(s) for SSIDs {info['trusted_ssids']} -> {info['path']}")
                return

            trusted = load_trusted()
            annotated, alerts = evaluate_baseline(aps, trusted)
            render_cli(annotated, alerts, prev_rssi, source, scan_no, clear=not args.once)

            with open(SCANS_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp_utc": utc_iso(), "source": source, "aps": annotated}, separators=(",", ":")) + "\n")
            if alerts:
                with open(ALERTS_LOG, "a", encoding="utf-8") as f:
                    for al in alerts:
                        f.write(json.dumps(al, separators=(",", ":")) + "\n")

            prev_rssi = {a["bssid"]: a["power_dbm"] for a in aps}
            if args.once:
                break
            rem = args.interval - (time.monotonic() - t0)
            if rem > 0.1:
                time.sleep(rem)
    except KeyboardInterrupt:
        print("\nStopped Wi-Fi Guard.")


if __name__ == "__main__":
    main()
