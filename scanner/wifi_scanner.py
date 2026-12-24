#!/usr/bin/env python3
"""Step 1 — Real-Time Wi-Fi Access Point Telemetry Scanner (Standard OS Scan API).

Uses Android's built-in Wi-Fi scan API (`cmd wifi start-scan` + `cmd wifi list-scan-results`)
over wireless ADB to collect accurate live AP beacon telemetry:
  - BSSID, SSID (or <hidden>)
  - Frequency (MHz), Channel, Band (2.4 / 5 / 6 GHz)
  - Power / RSSI (dBm) and per-scan ΔdB change
  - Encryption (OPEN, WEP, WPA-PSK, WPA/WPA2-PSK, WPA2-PSK, WPA2/WPA3, WPA3-SAE, Enterprise)
  - Cipher suite and beacon age (seconds)

Logs every scan snapshot to `data/scans.jsonl` for Step 2 (Real-Time Visualizer).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"

# Regex for Android `cmd wifi list-scan-results` lines:
#   8c:a3:99:f1:01:a1       2412        -42              0.048    Airtel_alan_8063                  [WPA-PSK-...][ESS]
SCAN_LINE_RE = re.compile(
    r"^\s*([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\s+"
    r"(\d+)\s+"
    r"(-?\d+)\s+"
    r"([><]?\d+(?:\.\d+)?)\s+"
    r"(.*?)\s+"
    r"(\[.*\])\s*$"
)


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def freq_to_channel_band(freq_mhz: int) -> tuple[int, str]:
    if 2412 <= freq_mhz <= 2472:
        return (freq_mhz - 2407) // 5, "2.4 GHz"
    if freq_mhz == 2484:
        return 14, "2.4 GHz"
    if 5000 <= freq_mhz <= 5895:
        return (freq_mhz - 5000) // 5, "5 GHz"
    if 5955 <= freq_mhz <= 7115:
        return (freq_mhz - 5950) // 5, "6 GHz"
    return 0, "Unknown"


def parse_encryption(flags: str) -> tuple[str, str]:
    """Decode Android scan result capability flags into (encryption_label, cipher)."""
    u = flags.upper()
    has_sae = "SAE" in u
    has_wpa2 = "WPA2-" in u or "RSN-" in u
    has_wpa1 = "WPA-PSK" in u or "WPA-EAP" in u
    has_eap = "EAP" in u
    has_wep = "WEP" in u
    has_owe = "OWE" in u

    # Cipher detection
    ciphers = []
    if "GCMP" in u:
        ciphers.append("GCMP")
    if "CCMP" in u:
        ciphers.append("CCMP")
    if "TKIP" in u:
        ciphers.append("TKIP")
    cipher = "+".join(ciphers) if ciphers else "NONE"

    if has_eap:
        if "SUITE_B" in u or has_sae:
            return "WPA3-Enterprise", cipher
        return "WPA2-Enterprise", cipher
    if has_sae and ("PSK" in u):
        return "WPA2/WPA3", cipher
    if has_sae:
        return "WPA3-SAE", cipher
    if has_wpa1 and has_wpa2:
        return "WPA/WPA2-PSK", cipher
    if has_wpa2:
        return "WPA2-PSK", cipher
    if has_wpa1:
        return "WPA-PSK", cipher
    if has_owe:
        return "OWE", cipher
    if has_wep:
        return "WEP", cipher
    return "OPEN", "NONE"


def rssi_to_quality(dbm: int) -> int:
    if dbm >= -50:
        return 100
    if dbm <= -100:
        return 0
    return 2 * (dbm + 100)


def parse_android_scan_output(text: str) -> list[dict[str, Any]]:
    aps: list[dict[str, Any]] = []
    for line in text.splitlines():
        m = SCAN_LINE_RE.match(line)
        if not m:
            continue
        bssid = m.group(1).lower()
        freq = int(m.group(2))
        rssi = int(m.group(3))
        age_raw = m.group(4)
        ssid = m.group(5).strip() or "<hidden>"
        flags = m.group(6).strip()

        ch, band = freq_to_channel_band(freq)
        enc, cipher = parse_encryption(flags)
        try:
            age_s = float(age_raw.lstrip("><"))
        except ValueError:
            age_s = 999.0

        aps.append(
            {
                "bssid": bssid,
                "ssid": ssid,
                "freq_mhz": freq,
                "channel": ch,
                "band": band,
                "power_dbm": rssi,
                "quality_pct": rssi_to_quality(rssi),
                "encryption": enc,
                "cipher": cipher,
                "age_s": round(age_s, 3),
                "flags": flags,
            }
        )

    aps.sort(key=lambda a: (-a["power_dbm"], a["ssid"], a["bssid"]))
    return aps


def scan_tablet_adb(target: str, trigger_fresh: bool = True, settle_s: float = 2.2) -> list[dict[str, Any]]:
    """Trigger a fresh standard Android Wi-Fi scan over ADB and return parsed AP telemetry."""
    if trigger_fresh:
        subprocess.run(
            ["adb", "-s", target, "shell", "cmd wifi start-scan"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        time.sleep(settle_s)
    res = subprocess.run(
        ["adb", "-s", target, "shell", "cmd wifi list-scan-results"],
        capture_output=True,
        text=True,
        timeout=8,
        check=True,
    )
    return parse_android_scan_output(res.stdout)


def print_table(aps: list[dict[str, Any]], prev_rssi: dict[str, int], scan_num: int, ts_iso: str) -> None:
    print(f"\n=== Scan #{scan_num} @ {ts_iso} ({len(aps)} Access Points) ===")
    hdr = f"{'BSSID':19s} {'SSID':24s} {'BAND':7s} {'CH':>3s} {'PWR(dBm)':>9s} {'ΔdB':>5s} {'ENCRYPTION':15s} {'CIPHER':10s} {'AGE(s)':>7s}"
    print(hdr)
    print("-" * len(hdr))
    for ap in aps:
        b = ap["bssid"]
        p = ap["power_dbm"]
        delta = p - prev_rssi[b] if b in prev_rssi else 0
        delta_s = f"{delta:+d}" if b in prev_rssi else "new"
        ssid_disp = ap["ssid"][:24]
        print(
            f"{b:19s} {ssid_disp:24s} {ap['band']:7s} {ap['channel']:>3d} "
            f"{p:>6d} dBm {delta_s:>5s} {ap['encryption']:15s} {ap['cipher']:10s} {ap['age_s']:>7.2f}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Step 1: Live Wi-Fi AP Telemetry Scanner (via Tablet ADB)")
    parser.add_argument("--adb", default="192.168.1.16:5555", help="ADB device serial or IP:port")
    parser.add_argument("--interval", type=float, default=3.0, help="Seconds between scans (default: 3.0)")
    parser.add_argument("--count", type=int, default=0, help="Number of scans to run (0 = continuous)")
    parser.add_argument("--once", action="store_true", help="Run a single fresh scan and exit")
    parser.add_argument("--no-log", action="store_true", help="Do not append to data/scans.jsonl")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DATA_DIR / "scans.jsonl"

    total_runs = 1 if args.once else args.count
    prev_rssi: dict[str, int] = {}
    run_idx = 0

    try:
        while True:
            run_idx += 1
            t0 = time.monotonic()
            aps = scan_tablet_adb(args.adb, trigger_fresh=True, settle_s=2.2)
            ts = utc_iso()
            print_table(aps, prev_rssi, run_idx, ts)

            if not args.no_log:
                record = {"timestamp_utc": ts, "source": args.adb, "count": len(aps), "aps": aps}
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, separators=(",", ":")) + "\n")

            prev_rssi = {ap["bssid"]: ap["power_dbm"] for ap in aps}
            if total_runs > 0 and run_idx >= total_runs:
                break
            rem = args.interval - (time.monotonic() - t0)
            if rem > 0.1:
                time.sleep(rem)
    except KeyboardInterrupt:
        print("\nStopped scanner.")


if __name__ == "__main__":
    main()
