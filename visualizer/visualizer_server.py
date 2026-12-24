#!/usr/bin/env python3
"""Step 2 — Wi-Fi Guard Wave-Particle Visualizer Server (Termux & Linux PC).

Self-contained zero-dependency Python 3 HTTP + SSE server that:
  - Continuously scans real nearby Wi-Fi APs via `termux-wifi-scaninfo` (when
    running inside Termux on Android) OR via `adb -s <target> shell cmd wifi`
    (when running on a Linux PC connected to the tablet).
  - Evaluates every AP against the defensive allowlist (`trusted_aps.json`) for
    unauthorized BSSIDs, encryption downgrades, and lookalike SSIDs.
  - Streams live AP snapshots, per-AP RSSI history, and defensive alerts via
    Server-Sent Events (SSE) to the Wave-Particle RF Field Visualizer UI.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import mimetypes
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
GUARD_DIR = Path.home() / "wifi-guard"
TRUSTED_FILE = GUARD_DIR / "trusted_aps.json"
SCANS_LOG = GUARD_DIR / "scans.jsonl"
ALERTS_LOG = GUARD_DIR / "alerts.jsonl"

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
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if ca == cb else 1)))
        prev = cur
    return prev[-1]


def parse_termux_json(raw: str) -> list[dict[str, Any]]:
    rows = json.loads(raw)
    if not isinstance(rows, list):
        return []
    aps = []
    for r in rows:
        b = str(r.get("bssid") or "").strip().lower()
        if not b:
            continue
        freq = int(r.get("frequency_mhz") or 0)
        ch, band = freq_to_ch_band(freq)
        rssi = int(r.get("rssi") if r.get("rssi") is not None else -100)
        ssid = str(r.get("ssid") or "").strip() or "<hidden>"
        caps = str(r.get("capabilities") or "")
        aps.append(
            {
                "bssid": b,
                "ssid": ssid,
                "freq_mhz": freq,
                "channel": ch,
                "band": band,
                "power_dbm": rssi,
                "encryption": parse_capabilities(caps) if caps else "UNKNOWN",
            }
        )
    aps.sort(key=lambda x: (-x["power_dbm"], x["ssid"], x["bssid"]))
    return aps


def parse_cmd_wifi(text: str) -> list[dict[str, Any]]:
    aps = []
    for line in text.splitlines():
        m = CMD_WIFI_RE.match(line)
        if not m:
            continue
        freq = int(m.group(2))
        ch, band = freq_to_ch_band(freq)
        aps.append(
            {
                "bssid": m.group(1).lower(),
                "ssid": m.group(5).strip() or "<hidden>",
                "freq_mhz": freq,
                "channel": ch,
                "band": band,
                "power_dbm": int(m.group(3)),
                "encryption": parse_capabilities(m.group(6).strip()),
            }
        )
    aps.sort(key=lambda x: (-x["power_dbm"], x["ssid"], x["bssid"]))
    return aps


class SSEHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[tuple[str, str]]] = []

    def subscribe(self) -> queue.Queue[tuple[str, str]]:
        q: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=64)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, str]]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        payload = json.dumps(data, separators=(",", ":"))
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait((event, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event, payload))
                except Exception:
                    pass


class WifiGuardEngine:
    def __init__(self, source: str, adb_target: str, interval_s: float, hub: SSEHub):
        self.source = source
        self.adb_target = adb_target
        self.interval_s = max(2.5, interval_s)
        self.hub = hub
        self._lock = threading.RLock()
        self._stop = threading.Event()

        GUARD_DIR.mkdir(parents=True, exist_ok=True)
        self.trusted = self._load_trusted()
        self.latest_aps: list[dict[str, Any]] = []
        self.latest_alerts: list[dict[str, Any]] = []
        self.alert_history: collections.deque[dict[str, Any]] = collections.deque(maxlen=80)
        self.rssi_series: dict[str, collections.deque[dict[str, Any]]] = {}
        self.prev_rssi: dict[str, int] = {}
        self.scan_count = 0
        self.last_scan_utc: str | None = None
        self.error: str | None = None
        self.test_rogue_enabled: bool = False

    def _load_trusted(self) -> dict[str, Any]:
        if not TRUSTED_FILE.exists():
            return {"trusted_ssids": {}, "updated_utc": None}
        try:
            return json.loads(TRUSTED_FILE.read_text("utf-8"))
        except Exception:
            return {"trusted_ssids": {}, "updated_utc": None}

    def _save_trusted(self) -> None:
        self.trusted["updated_utc"] = utc_iso()
        TRUSTED_FILE.write_text(json.dumps(self.trusted, indent=2), encoding="utf-8")

    def trust_ap(self, bssid: str, ssid: str, encryption: str, channel: int) -> dict[str, Any]:
        with self._lock:
            ssids = self.trusted.setdefault("trusted_ssids", {})
            entry = ssids.setdefault(ssid, {"bssids": [], "min_encryption": encryption, "channels": []})
            b = bssid.lower()
            if b not in entry["bssids"]:
                entry["bssids"].append(b)
            if channel and channel not in entry["channels"]:
                entry["channels"].append(channel)
            if ENC_RANK.get(encryption, -1) > ENC_RANK.get(entry.get("min_encryption", ""), -1):
                entry["min_encryption"] = encryption
            self._save_trusted()
            self._re_evaluate_locked()
            snap = self.snapshot()
        self.hub.publish("scan", snap)
        return snap

    def untrust_ap(self, bssid: str, ssid: str) -> dict[str, Any]:
        with self._lock:
            ssids = self.trusted.setdefault("trusted_ssids", {})
            entry = ssids.get(ssid)
            if entry and bssid.lower() in entry.get("bssids", []):
                entry["bssids"].remove(bssid.lower())
                if not entry["bssids"]:
                    del ssids[ssid]
            self._save_trusted()
            self._re_evaluate_locked()
            snap = self.snapshot()
        self.hub.publish("scan", snap)
        return snap

    def enroll_all_current(self) -> dict[str, Any]:
        with self._lock:
            ssids = self.trusted.setdefault("trusted_ssids", {})
            for ap in self.latest_aps:
                if ap.get("simulated") or ap["ssid"] == "<hidden>":
                    continue
                entry = ssids.setdefault(ap["ssid"], {"bssids": [], "min_encryption": ap["encryption"], "channels": []})
                if ap["bssid"] not in entry["bssids"]:
                    entry["bssids"].append(ap["bssid"])
                if ap["channel"] and ap["channel"] not in entry["channels"]:
                    entry["channels"].append(ap["channel"])
            self._save_trusted()
            self._re_evaluate_locked()
            snap = self.snapshot()
        self.hub.publish("scan", snap)
        return snap

    def toggle_test_rogue(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.test_rogue_enabled = bool(enabled)
        self.poll_once()
        return self.snapshot()

    def _scan_raw(self) -> list[dict[str, Any]]:
        if self.source == "termux":
            res = subprocess.run(["termux-wifi-scaninfo"], capture_output=True, text=True, timeout=12)
            if res.returncode != 0:
                raise RuntimeError(res.stderr.strip() or "termux-wifi-scaninfo failed")
            return parse_termux_json(res.stdout)
        if self.source == "adb":
            subprocess.run(
                ["adb", "-s", self.adb_target, "shell", "cmd wifi start-scan"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            time.sleep(2.0)
            res = subprocess.run(
                ["adb", "-s", self.adb_target, "shell", "cmd wifi list-scan-results"],
                capture_output=True,
                text=True,
                timeout=8,
                check=True,
            )
            return parse_cmd_wifi(res.stdout)
        raise RuntimeError(f"Unsupported source: {self.source}")

    def _evaluate_aps(self, raw_aps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ssids = self.trusted.get("trusted_ssids") or {}
        annotated = []
        alerts = []
        ts = utc_iso()

        for ap in raw_aps:
            item = dict(ap)
            b = item["bssid"]
            ssid = item["ssid"]
            enc = item["encryption"]
            p = item["power_dbm"]
            item["delta_db"] = (p - self.prev_rssi[b]) if b in self.prev_rssi else 0
            status = "OBSERVED"
            reasons = []

            if ssid in ssids:
                pol = ssids[ssid]
                if b in pol.get("bssids", []):
                    status = "TRUSTED"
                else:
                    status = "ALERT:ROGUE_BSSID"
                    reasons.append(f"Unauthorized BSSID {b} on trusted SSID '{ssid}'")
                req = pol.get("min_encryption", "")
                if enc in ENC_RANK and req in ENC_RANK and ENC_RANK[enc] < ENC_RANK[req]:
                    status = "ALERT:DOWNGRADE"
                    reasons.append(f"Security downgrade on '{ssid}': {enc} < {req}")
            elif ssid != "<hidden>":
                for t_ssid in ssids:
                    if ssid.strip().lower() == t_ssid.strip().lower() and ssid != t_ssid:
                        status = "ALERT:LOOKALIKE"
                        reasons.append(f"Confusable SSID '{ssid}' mimics '{t_ssid}'")
                        break
                    if len(t_ssid) >= 5 and edit_distance(ssid.lower(), t_ssid.lower()) <= 2:
                        status = "ALERT:LOOKALIKE"
                        reasons.append(f"Lookalike SSID '{ssid}' mimics '{t_ssid}'")
                        break

            item["status"] = status
            item["reasons"] = reasons
            annotated.append(item)
            if reasons:
                alerts.append(
                    {
                        "timestamp_utc": ts,
                        "severity": "CRITICAL" if "DOWNGRADE" in status else "HIGH",
                        "status": status,
                        "bssid": b,
                        "ssid": ssid,
                        "channel": item["channel"],
                        "band": item["band"],
                        "power_dbm": p,
                        "encryption": enc,
                        "reasons": reasons,
                    }
                )
        return annotated, alerts

    def _re_evaluate_locked(self) -> None:
        base_aps = [
            {k: v for k, v in a.items() if k not in ("status", "reasons", "delta_db")}
            for a in self.latest_aps
        ]
        ann, al = self._evaluate_aps(base_aps)
        self.latest_aps = ann
        self.latest_alerts = al

    def poll_once(self) -> None:
        try:
            raw_aps = self._scan_raw()
            err = None
        except Exception as exc:
            raw_aps = []
            err = str(exc)

        with self._lock:
            if self.test_rogue_enabled:
                # Inject a safe synthetic test anomaly matching a trusted SSID so users can verify UI alerts
                ssids = list((self.trusted.get("trusted_ssids") or {}).keys())
                target_ssid = ssids[0] if ssids else (raw_aps[0]["ssid"] if raw_aps else "Trusted_WiFi")
                raw_aps.append(
                    {
                        "bssid": "02:fe:ed:fa:ce:01",
                        "ssid": target_ssid,
                        "freq_mhz": 2437,
                        "channel": 6,
                        "band": "2.4G",
                        "power_dbm": -32,
                        "encryption": "OPEN",
                        "simulated": True,
                    }
                )
                raw_aps.sort(key=lambda x: (-x["power_dbm"], x["ssid"], x["bssid"]))

            if err is None or raw_aps:
                now_t = round(time.time(), 2)
                ts = utc_iso()
                annotated, alerts = self._evaluate_aps(raw_aps)
                self.latest_aps = annotated
                self.latest_alerts = alerts
                self.scan_count += 1
                self.last_scan_utc = ts
                self.error = err
                for ap in annotated:
                    b = ap["bssid"]
                    self.prev_rssi[b] = ap["power_dbm"]
                    dq = self.rssi_series.setdefault(b, collections.deque(maxlen=45))
                    dq.append({"t": now_t, "dbm": ap["power_dbm"]})
                for al in alerts:
                    self.alert_history.appendleft(al)
                try:
                    with open(SCANS_LOG, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"timestamp_utc": ts, "source": self.source, "aps": annotated}, separators=(",", ":")) + "\n")
                    if alerts:
                        with open(ALERTS_LOG, "a", encoding="utf-8") as f:
                            for al in alerts:
                                f.write(json.dumps(al, separators=(",", ":")) + "\n")
                except Exception:
                    pass
            else:
                self.error = err
            snap = self.snapshot()
        self.hub.publish("scan", snap)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            series = {
                ap["bssid"]: list(self.rssi_series.get(ap["bssid"], []))
                for ap in self.latest_aps[:12]
            }
            return {
                "source": self.source,
                "scan_count": self.scan_count,
                "last_scan_utc": self.last_scan_utc,
                "error": self.error,
                "test_rogue": self.test_rogue_enabled,
                "trusted_ssids": list((self.trusted.get("trusted_ssids") or {}).keys()),
                "aps": list(self.latest_aps),
                "alerts": list(self.latest_alerts),
                "alert_history": list(self.alert_history)[:30],
                "series": series,
            }

    def start(self) -> None:
        threading.Thread(target=self._loop, name="wifi-scan-loop", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = time.monotonic()
            self.poll_once()
            rem = self.interval_s - (time.monotonic() - t0)
            if rem > 0.2:
                self._stop.wait(rem)


class EspWaveSensor:
    """Listens on UDP :9876 for 20-50 Hz ESP8266 RSSI packets and detects hand-wave RF disturbances."""

    def __init__(self, udp_port: int, hub: SSEHub):
        self.udp_port = udp_port
        self.hub = hub
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self.sock: socket.socket | None = None

        self.threshold: float = 2.2
        self.ema_alpha: float = 0.45
        self.quiet_sigma: float = 0.55
        self.ema_rssi: float | None = None
        self.baseline: float | None = None
        self.disturbed: bool = False
        self._above = 0
        self._below = 0
        self._short: collections.deque[float] = collections.deque(maxlen=12)
        self._base: collections.deque[float] = collections.deque(maxlen=220)
        self._ts: collections.deque[float] = collections.deque(maxlen=40)
        self.wave_hist: collections.deque[dict[str, Any]] = collections.deque(maxlen=120)
        self.last_node: str = ""
        self.last_ip: str = ""
        self.last_seen: float = 0.0
        self.last_ch: int = 0
        self.disturbance_count: int = 0
        self._cal_until: float = 0.0
        self._cal_buf: list[float] = []
        self._last_emit: float = 0.0

    def start(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            pass
        self.sock.bind(("0.0.0.0", self.udp_port))
        self.sock.settimeout(0.4)
        threading.Thread(target=self._loop, name="esp-udp-wave", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass

    def calibrate(self, seconds: float = 4.0) -> dict[str, Any]:
        with self._lock:
            self._cal_buf.clear()
            self._cal_until = time.monotonic() + max(2.0, min(10.0, seconds))
        snap = self.status()
        self.hub.publish("wave", snap)
        return snap

    def set_threshold(self, threshold: float) -> dict[str, Any]:
        with self._lock:
            self.threshold = max(1.0, min(6.0, float(threshold)))
        snap = self.status()
        self.hub.publish("wave", snap)
        return snap

    def ingest(self, node: str, rssi: float, ch: int, ip: str, addr: tuple[str, int] | None) -> None:
        now = time.time()
        mono = time.monotonic()
        with self._lock:
            self.last_node = node
            self.last_ip = ip
            self.last_seen = now
            if ch:
                self.last_ch = ch

            if self.ema_rssi is None:
                self.ema_rssi = rssi
                self.baseline = rssi
            else:
                self.ema_rssi = self.ema_alpha * rssi + (1.0 - self.ema_alpha) * self.ema_rssi

            calibrating = mono < self._cal_until
            if calibrating:
                self._cal_buf.append(self.ema_rssi)
            elif self._cal_buf:
                vals = sorted(self._cal_buf)
                med = vals[len(vals) // 2]
                devs = sorted(abs(x - med) for x in vals)
                mad = 1.4826 * devs[len(devs) // 2]
                self.baseline = med
                self.quiet_sigma = max(0.30, min(2.5, mad * 1.15))
                self._base.clear()
                for x in self._cal_buf[-150:]:
                    self._base.append(x)
                self._cal_buf.clear()

            self._short.append(self.ema_rssi)
            self._ts.append(mono)
            if not self.disturbed:
                self._base.append(self.ema_rssi)
            if self._base:
                bw = sorted(self._base)
                tr = max(0, len(bw) // 10)
                core = bw[tr : len(bw) - tr] if len(bw) > 10 else bw
                self.baseline = sum(core) / len(core)

            base = self.baseline if self.baseline is not None else self.ema_rssi
            delta = self.ema_rssi - base
            if len(self._short) >= 4:
                sm = sum(self._short) / len(self._short)
                s_std = math.sqrt(sum((x - sm) ** 2 for x in self._short) / len(self._short))
                slope = abs(self._short[-1] - self._short[-3])
            else:
                s_std = 0.0
                slope = 0.0

            sig = max(0.30, self.quiet_sigma)
            score = round(0.45 * (abs(delta) / sig) + 0.35 * ((s_std / sig) * 1.6) + 0.20 * ((slope / sig) * 0.9), 2)

            prev_state = self.disturbed
            if not calibrating:
                if score >= self.threshold:
                    self._above += 1
                    self._below = 0
                    if not self.disturbed and self._above >= 2:
                        self.disturbed = True
                        self.disturbance_count += 1
                else:
                    self._above = 0
                    if self.disturbed:
                        self._below += 1
                        if self._below >= 7:
                            self.disturbed = False

            hz = 0.0
            if len(self._ts) >= 5:
                span = self._ts[-1] - self._ts[0]
                if span > 0.05:
                    hz = round((len(self._ts) - 1) / span, 1)

            pt = {
                "t": round(now, 3),
                "online": True,
                "node": self.last_node,
                "ip": self.last_ip,
                "ch": self.last_ch,
                "raw": round(rssi, 1),
                "rssi": round(self.ema_rssi, 1),
                "base": round(base, 1),
                "delta_db": round(delta, 2),
                "score": score,
                "threshold": self.threshold,
                "quiet_sigma": round(self.quiet_sigma, 2),
                "disturbed": self.disturbed,
                "calibrating": calibrating,
                "hz": hz,
                "count": self.disturbance_count,
            }
            self.wave_hist.append({"t": pt["t"], "rssi": pt["rssi"], "base": pt["base"], "disturbed": pt["disturbed"]})
            should_emit = (prev_state != self.disturbed) or (mono - self._last_emit >= 0.045)
            if should_emit:
                self._last_emit = mono
            send_alert = self.disturbed and addr is not None

        if send_alert and self.sock is not None:
            try:
                self.sock.sendto(b"ALERT", addr)
            except OSError:
                pass
        if should_emit:
            self.hub.publish("wave", pt)

    def status(self) -> dict[str, Any]:
        now = time.time()
        mono = time.monotonic()
        with self._lock:
            online = (now - self.last_seen) < 4.0
            last = self.wave_hist[-1] if self.wave_hist else None
            return {
                "online": online,
                "node": self.last_node,
                "ip": self.last_ip,
                "ch": self.last_ch,
                "rssi": last["rssi"] if last else None,
                "base": last["base"] if last else None,
                "delta_db": round((last["rssi"] - last["base"]), 2) if last else 0.0,
                "score": 0.0,
                "threshold": self.threshold,
                "quiet_sigma": round(self.quiet_sigma, 2),
                "disturbed": self.disturbed if online else False,
                "calibrating": mono < self._cal_until,
                "hz": 0.0,
                "count": self.disturbance_count,
                "history": list(self.wave_hist)[-80:],
            }

    def _loop(self) -> None:
        assert self.sock is not None
        while not self._stop.is_set():
            try:
                raw, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            text = raw.decode("utf-8", "replace").strip()
            if not text or not text.startswith("{"):
                continue
            try:
                msg = json.loads(text)
            except Exception:
                continue
            if "rssi" in msg and msg.get("type", "rssi") == "rssi":
                self.ingest(
                    node=str(msg.get("node") or "esp8266-1"),
                    rssi=float(msg["rssi"]),
                    ch=int(msg.get("ch") or 0),
                    ip=str(msg.get("src_ip") or addr[0]),
                    addr=addr,
                )


def make_handler(engine: WifiGuardEngine, wave: EspWaveSensor, hub: SSEHub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            if args and str(args[1]).startswith(("4", "5")):
                super().log_message(fmt, *args)

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(min(n, 200_000)).decode("utf-8"))

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (STATIC / clean).resolve()
            if not str(target).startswith(str(STATIC.resolve())) or not target.is_file():
                self.send_error(404, "Not Found")
                return
            data = target.read_bytes()
            ctype, _ = mimetypes.guess_type(str(target))
            self.send_response(200)
            self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/state":
                snap = engine.snapshot()
                snap["wave"] = wave.status()
                self._send_json(snap)
                return
            if path == "/api/events":
                self._handle_sse()
                return
            self._serve_static(path)

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/trust":
                snap = engine.trust_ap(
                    str(body.get("bssid") or ""),
                    str(body.get("ssid") or ""),
                    str(body.get("encryption") or "WPA2-PSK"),
                    int(body.get("channel") or 0),
                )
                self._send_json(snap)
                return
            if path == "/api/untrust":
                snap = engine.untrust_ap(str(body.get("bssid") or ""), str(body.get("ssid") or ""))
                self._send_json(snap)
                return
            if path == "/api/enroll-all":
                self._send_json(engine.enroll_all_current())
                return
            if path == "/api/test-rogue":
                self._send_json(engine.toggle_test_rogue(bool(body.get("enabled", False))))
                return
            if path == "/api/scan-now":
                threading.Thread(target=engine.poll_once, daemon=True).start()
                self._send_json({"ok": True})
                return
            if path == "/api/wave/calibrate":
                self._send_json(wave.calibrate(float(body.get("seconds", 4.0))))
                return
            if path == "/api/wave/config":
                self._send_json(wave.set_threshold(float(body.get("threshold", 2.2))))
                return
            self._send_json({"error": "Unknown endpoint"}, status=404)

        def _handle_sse(self) -> None:
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = hub.subscribe()
            try:
                init = json.dumps(engine.snapshot(), separators=(",", ":"))
                self.wfile.write(f"event: scan\ndata: {init}\n\n".encode("utf-8"))
                winit = json.dumps(wave.status(), separators=(",", ":"))
                self.wfile.write(f"event: wave\ndata: {winit}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        ev, payload = q.get(timeout=12.0)
                        msg = f"event: {ev}\ndata: {payload}\n\n".encode("utf-8")
                    except queue.Empty:
                        msg = b": keepalive\n\n"
                    self.wfile.write(msg)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.unsubscribe(q)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Wi-Fi Guard Step 2 — Wave-Particle Visualizer Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8844)
    parser.add_argument("--source", choices=["auto", "termux", "adb"], default="auto")
    parser.add_argument("--adb", default="192.168.1.16:5555", help="ADB target if --source adb")
    parser.add_argument("--interval", type=float, default=3.5)
    parser.add_argument("--udp-port", type=int, default=9876, help="UDP port for ESP8266 RSSI packets")
    args = parser.parse_args()

    src = args.source
    if src == "auto":
        src = "termux" if shutil.which("termux-wifi-scaninfo") else "adb"

    hub = SSEHub()
    engine = WifiGuardEngine(src, args.adb, args.interval, hub)
    wave = EspWaveSensor(args.udp_port, hub)
    engine.start()
    wave.start()

    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(engine, wave, hub))
    httpd.daemon_threads = True

    def _stop(_sig: int, _frm: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    print(f"Wi-Fi Guard Wave-Particle Visualizer ({src}): http://{args.host}:{args.port}/ (ESP UDP :{args.udp_port})", flush=True)
    try:
        httpd.serve_forever()
    finally:
        wave.stop()
        engine.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
