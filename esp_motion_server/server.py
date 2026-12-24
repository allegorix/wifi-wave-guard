#!/usr/bin/env python3
"""ESP Motion Sense — Real-Time Wi-Fi RSSI Motion Detector & Tablet Visualizer Server.

Receives high-rate (~20–50 Hz) link RSSI telemetry from one or more ESP8266 boards
(over UDP port 9876 or HTTP POST /api/ingest), applies real-time adaptive baseline
filtering, rolling variance / Z-score motion detection, and a 64-pt FFT fading-cadence
analyzer, then streams live waveform & motion alerts over Server-Sent Events (SSE)
to a tablet-friendly web dashboard.

Also includes a built-in realistic RF multipath motion simulator for immediate
testing and calibration before flashing hardware.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import mimetypes
import queue
import random
import signal
import socket
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"


def utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def compute_fft_64(samples: list[float]) -> list[float]:
    """Pure-Python 64-point radix-2 FFT magnitude spectrum (bins 1..31, normalized)."""
    n = 64
    if len(samples) < n:
        return [0.0] * 31
    tail = samples[-n:]
    mean = sum(tail) / n
    # Hann window + zero mean
    buf = [
        complex((tail[i] - mean) * 0.5 * (1.0 - math.cos(2.0 * math.pi * i / (n - 1))), 0.0)
        for i in range(n)
    ]
    # Bit-reversal
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            buf[i], buf[j] = buf[j], buf[i]
    # Cooley-Tukey butterflies
    size = 2
    while size <= n:
        half = size // 2
        ang = -2.0 * math.pi / size
        wstep = complex(math.cos(ang), math.sin(ang))
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for k in range(half):
                a = buf[start + k]
                b = buf[start + k + half] * w
                buf[start + k] = a + b
                buf[start + k + half] = a - b
                w *= wstep
        size <<= 1
    return [round(abs(buf[k]) / (n * 0.25), 3) for k in range(1, 32)]


class SSEHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[tuple[str, str]]] = []

    def subscribe(self) -> queue.Queue[tuple[str, str]]:
        q: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=160)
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


class MotionDetectorEngine:
    """Real-time RSSI denoising, adaptive baseline, Z-score motion detector, and event logger."""

    def __init__(self, hub: SSEHub, udp_sock_getter: Any = None):
        self.hub = hub
        self._udp_sock_getter = udp_sock_getter
        self._lock = threading.RLock()

        # Configurable parameters (tuned for low-latency <60ms detection + crisp accuracy)
        self.threshold: float = 2.4      # Disturbance score threshold for MOTION alert
        self.ema_alpha: float = 0.45     # Fast EMA smoothing (low phase lag)
        self.quiet_sigma: float = 0.65   # Calibrated quiet-room noise std-dev (dB, via MAD)

        # Rolling signal buffers (~8s @ 50 Hz)
        self.history: collections.deque[dict[str, Any]] = collections.deque(maxlen=360)
        self._short_win: collections.deque[float] = collections.deque(maxlen=12)   # ~0.24s crisp window
        self._base_win: collections.deque[float] = collections.deque(maxlen=250)   # ~5s quiet baseline
        self._fft_win: collections.deque[float] = collections.deque(maxlen=64)
        self._ts_win: collections.deque[float] = collections.deque(maxlen=40)

        # State
        self.ema_rssi: float | None = None
        self.baseline: float | None = None
        self.motion_active: bool = False
        self._above_streak: int = 0
        self._below_streak: int = 0
        self._active_event: dict[str, Any] | None = None
        self.events: collections.deque[dict[str, Any]] = collections.deque(maxlen=120)
        self.nodes: dict[str, dict[str, Any]] = {}

        # Calibration state
        self._calibrating_until: float = 0.0
        self._cal_samples: list[float] = []

        # Built-in RF multipath simulator
        self.sim_enabled: bool = False
        self._sim_trigger_until: float = 0.0
        self._sim_stop = threading.Event()
        self._sim_thread = threading.Thread(target=self._sim_loop, name="rf-sim", daemon=True)
        self._sim_thread.start()

    def start_calibration(self, seconds: float = 5.0) -> dict[str, Any]:
        with self._lock:
            self._cal_samples.clear()
            self._calibrating_until = time.monotonic() + max(2.0, min(15.0, seconds))
        st = self.status()
        self.hub.publish("status", st)
        return st

    def set_config(self, threshold: float | None = None, ema_alpha: float | None = None) -> dict[str, Any]:
        with self._lock:
            if threshold is not None:
                self.threshold = max(1.0, min(8.0, float(threshold)))
            if ema_alpha is not None:
                self.ema_alpha = max(0.05, min(0.95, float(ema_alpha)))
        st = self.status()
        self.hub.publish("status", st)
        return st

    def set_simulator(self, enabled: bool, trigger_pass: bool = False) -> dict[str, Any]:
        with self._lock:
            self.sim_enabled = bool(enabled)
            if trigger_pass:
                self.sim_enabled = True
                self._sim_trigger_until = time.monotonic() + 3.2
        st = self.status()
        self.hub.publish("status", st)
        return st

    def clear_events(self) -> None:
        with self._lock:
            self.events.clear()
        self.hub.publish("status", self.status())

    def ingest(
        self,
        node: str,
        rssi: float,
        seq: int = 0,
        ch: int = 0,
        addr: tuple[str, int] | None = None,
        simulated: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        mono = time.monotonic()
        with self._lock:
            # Track per-node status
            self.nodes[node] = {
                "node": node,
                "last_seen": now,
                "last_seen_utc": utc_iso(now),
                "rssi": round(rssi, 1),
                "ch": ch,
                "seq": seq,
                "ip": addr[0] if addr else ("simulator" if simulated else "http"),
                "simulated": simulated,
            }

            # Smooth signal with EMA
            if self.ema_rssi is None:
                self.ema_rssi = rssi
                self.baseline = rssi
            else:
                self.ema_rssi = self.ema_alpha * rssi + (1.0 - self.ema_alpha) * self.ema_rssi

            # Calibration mode collects quiet room baseline & robust MAD sigma
            calibrating = mono < self._calibrating_until
            if calibrating:
                self._cal_samples.append(self.ema_rssi)
            elif self._cal_samples:
                vals = sorted(self._cal_samples)
                med = vals[len(vals) // 2]
                abs_dev = sorted(abs(x - med) for x in vals)
                mad_sigma = 1.4826 * abs_dev[len(abs_dev) // 2]
                self.baseline = med
                self.quiet_sigma = max(0.30, min(3.0, mad_sigma * 1.15))
                self._base_win.clear()
                for x in self._cal_samples[-150:]:
                    self._base_win.append(x)
                self._cal_samples.clear()
                self.hub.publish("status", self.status())

            self._short_win.append(self.ema_rssi)
            self._fft_win.append(self.ema_rssi)
            self._ts_win.append(mono)

            # Adaptive baseline updates slowly ONLY when quiet (median-trimmed for outlier immunity)
            if not self.motion_active:
                self._base_win.append(self.ema_rssi)
            if self._base_win:
                bw = sorted(self._base_win)
                trim = max(0, len(bw) // 10)
                core = bw[trim : len(bw) - trim] if len(bw) > 10 else bw
                self.baseline = sum(core) / len(core)

            base = self.baseline if self.baseline is not None else self.ema_rssi
            delta_db = self.ema_rssi - base

            # 3-component low-latency disturbance score:
            #   1) Instantaneous deviation from baseline (|delta_db| / sigma)
            #   2) Short-window RMS variance (s_std / sigma)
            #   3) Fast slope/derivative spike (|x[t] - x[t-2]| / sigma) for <50ms edge response
            if len(self._short_win) >= 4:
                s_mean = sum(self._short_win) / len(self._short_win)
                s_std = math.sqrt(sum((x - s_mean) ** 2 for x in self._short_win) / len(self._short_win))
                slope_jump = abs(self._short_win[-1] - self._short_win[-3])
            else:
                s_std = 0.0
                slope_jump = 0.0

            sigma = max(0.30, self.quiet_sigma)
            z_inst = abs(delta_db) / sigma
            z_var = (s_std / sigma) * 1.6
            z_slope = (slope_jump / sigma) * 0.9
            score = round(0.45 * z_inst + 0.35 * z_var + 0.20 * z_slope, 2)

            # Snappy hysteresis state machine (2 samples ~40ms onset; 8 samples ~160ms clear)
            if not calibrating:
                if score >= self.threshold:
                    self._above_streak += 1
                    self._below_streak = 0
                    if not self.motion_active and self._above_streak >= 2:
                        self.motion_active = True
                        self._active_event = {
                            "id": f"mot-{int(now * 1000)}",
                            "node": node,
                            "start_ts": now,
                            "start_utc": utc_iso(now),
                            "end_utc": None,
                            "duration_s": 0.0,
                            "peak_score": score,
                            "peak_delta_db": round(abs(delta_db), 2),
                            "min_rssi": round(rssi, 1),
                            "max_rssi": round(rssi, 1),
                            "active": True,
                        }
                        self.events.appendleft(self._active_event)
                        self.hub.publish("alert", dict(self._active_event))
                    elif self.motion_active and self._active_event is not None:
                        ev = self._active_event
                        ev["duration_s"] = round(now - ev["start_ts"], 2)
                        ev["peak_score"] = max(ev["peak_score"], score)
                        ev["peak_delta_db"] = max(ev["peak_delta_db"], round(abs(delta_db), 2))
                        ev["min_rssi"] = min(ev["min_rssi"], round(rssi, 1))
                        ev["max_rssi"] = max(ev["max_rssi"], round(rssi, 1))
                else:
                    self._above_streak = 0
                    if self.motion_active:
                        self._below_streak += 1
                        if self._active_event is not None:
                            self._active_event["duration_s"] = round(now - self._active_event["start_ts"], 2)
                        if self._below_streak >= 8:
                            self.motion_active = False
                            if self._active_event is not None:
                                self._active_event["active"] = False
                                self._active_event["end_utc"] = utc_iso(now)
                                self.hub.publish("alert", dict(self._active_event))
                                self._active_event = None

            # Estimate live sample rate (Hz)
            hz = 0.0
            if len(self._ts_win) >= 5:
                span = self._ts_win[-1] - self._ts_win[0]
                if span > 0.05:
                    hz = round((len(self._ts_win) - 1) / span, 1)

            # Compute lightweight FFT spectrum every 4th sample
            spectrum = None
            if len(self._fft_win) == 64 and (seq % 4 == 0):
                spectrum = compute_fft_64(list(self._fft_win))

            sample = {
                "t": round(now, 3),
                "node": node,
                "raw": round(rssi, 2),
                "smooth": round(self.ema_rssi, 2),
                "base": round(base, 2),
                "delta": round(delta_db, 2),
                "std": round(s_std, 2),
                "score": score,
                "motion": self.motion_active,
                "calibrating": calibrating,
                "hz": hz,
            }
            if spectrum is not None:
                sample["fft"] = spectrum
            self.history.append(sample)
            send_udp_alert = self.motion_active and addr is not None

        # Echo UDP ALERT packet back to the ESP8266 so its onboard LED lights up!
        if send_udp_alert and self._udp_sock_getter is not None:
            sock = self._udp_sock_getter()
            if sock is not None:
                try:
                    sock.sendto(b"ALERT", addr)
                except OSError:
                    pass

        self.hub.publish("sample", sample)
        return sample

    def status(self) -> dict[str, Any]:
        now = time.time()
        mono = time.monotonic()
        with self._lock:
            active_nodes = [
                dict(v, online=(now - v["last_seen"] < 5.0))
                for v in self.nodes.values()
            ]
            return {
                "motion_active": self.motion_active,
                "calibrating": mono < self._calibrating_until,
                "threshold": self.threshold,
                "ema_alpha": self.ema_alpha,
                "quiet_sigma": round(self.quiet_sigma, 2),
                "baseline_dbm": round(self.baseline, 1) if self.baseline is not None else None,
                "sim_enabled": self.sim_enabled,
                "nodes": active_nodes,
                "event_count": len(self.events),
            }

    def full_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self.status(),
                "history": list(self.history)[-260:],
                "events": list(self.events)[:60],
            }

    def stop(self) -> None:
        self._sim_stop.set()

    def _sim_loop(self) -> None:
        """Generates realistic 2.4 GHz multipath Fresnel fading when Simulator Mode is toggled on."""
        seq = 0
        next_auto_pass = time.monotonic() + 7.0
        while not self._sim_stop.is_set():
            if not self.sim_enabled:
                self._sim_stop.wait(0.15)
                continue
            mono = time.monotonic()
            # Trigger an automatic simulated walkthrough every ~14s in demo mode
            if mono >= next_auto_pass and mono > self._sim_trigger_until:
                self._sim_trigger_until = mono + 2.8
                next_auto_pass = mono + 14.0

            base = -54.0 + 0.25 * math.sin(mono * 0.35)
            noise = random.gauss(0.0, 0.55)
            disturbance = 0.0
            if mono < self._sim_trigger_until:
                rem = self._sim_trigger_until - mono
                env = math.sin(max(0.0, min(math.pi, (rem / 3.0) * math.pi)))
                # Fresnel-zone shadow dip + 2.5 Hz multipath walking ripple
                disturbance = env * (-5.8 + 3.2 * math.sin(mono * 16.5) + random.gauss(0.0, 0.9))

            seq += 1
            self.ingest(
                node="esp8266-sim",
                rssi=base + noise + disturbance,
                seq=seq,
                ch=6,
                simulated=True,
            )
            self._sim_stop.wait(0.02)  # 50 Hz low-latency stream


class UDPListener:
    def __init__(self, host: str, port: int, engine: MotionDetectorEngine, forward_to: tuple[str, int] | None = None):
        self.host = host
        self.port = port
        self.engine = engine
        self.forward_to = forward_to
        self.sock: socket.socket | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.host, self.port))
        self.sock.settimeout(0.5)
        threading.Thread(target=self._loop, name="udp-rx", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass

    def _loop(self) -> None:
        assert self.sock is not None
        while not self._stop.is_set():
            try:
                raw, addr = self.sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                if text.startswith("{"):
                    obj = json.loads(text)
                    self.engine.ingest(
                        node=str(obj.get("node") or addr[0]),
                        rssi=float(obj["rssi"]),
                        seq=int(obj.get("seq") or 0),
                        ch=int(obj.get("ch") or 0),
                        addr=addr,
                    )
                    if self.forward_to is not None:
                        try:
                            obj["src_ip"] = addr[0]
                            self.sock.sendto(json.dumps(obj, separators=(",", ":")).encode("utf-8"), self.forward_to)
                        except OSError:
                            pass
                elif text.startswith("RSSI,"):
                    # CSV format: RSSI,ms,seq,rssi,ch
                    parts = text.split(",")
                    if len(parts) >= 4:
                        self.engine.ingest(
                            node=addr[0],
                            rssi=float(parts[3]),
                            seq=int(parts[2]),
                            ch=int(parts[4]) if len(parts) >= 5 else 0,
                            addr=addr,
                        )
            except Exception:
                continue


def make_handler(engine: MotionDetectorEngine, hub: SSEHub, udp_port: int) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            if args and str(args[1]).startswith(("4", "5")):
                super().log_message(fmt, *args)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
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
                st = engine.full_state()
                st["udp_port"] = udp_port
                self._send_json(st)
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

            if path == "/api/calibrate":
                self._send_json(engine.start_calibration(float(body.get("seconds", 5.0))))
                return
            if path == "/api/config":
                self._send_json(engine.set_config(body.get("threshold"), body.get("ema_alpha")))
                return
            if path == "/api/sim":
                self._send_json(
                    engine.set_simulator(bool(body.get("enabled", False)), bool(body.get("trigger_pass", False)))
                )
                return
            if path == "/api/events/clear":
                engine.clear_events()
                self._send_json({"ok": True})
                return
            if path == "/api/ingest":
                if "rssi" not in body:
                    self._send_json({"error": "Missing rssi"}, status=400)
                    return
                sample = engine.ingest(
                    node=str(body.get("node") or "http-node"),
                    rssi=float(body["rssi"]),
                    seq=int(body.get("seq") or 0),
                    ch=int(body.get("ch") or 0),
                )
                self._send_json(sample)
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
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            q = hub.subscribe()
            try:
                init = json.dumps(engine.status(), separators=(",", ":"))
                self.wfile.write(f"event: status\ndata: {init}\n\n".encode("utf-8"))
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
    parser = argparse.ArgumentParser(description="ESP Motion Sense — RF RSSI Motion Visualizer Server")
    parser.add_argument("--host", default="0.0.0.0", help="HTTP bind host (default: 0.0.0.0 for tablet access)")
    parser.add_argument("--port", type=int, default=8790, help="HTTP dashboard port (default: 8790)")
    parser.add_argument("--udp-port", type=int, default=9876, help="UDP telemetry port for ESP8266 (default: 9876)")
    parser.add_argument("--demo", action="store_true", help="Start with RF multipath motion simulator enabled")
    parser.add_argument("--forward", default="", help="Optional IP:PORT to relay incoming ESP8266 UDP packets")
    args = parser.parse_args()

    fwd = None
    if args.forward and ":" in args.forward:
        fh, fp = args.forward.rsplit(":", 1)
        fwd = (fh, int(fp))

    hub = SSEHub()
    udp_holder: dict[str, UDPListener | None] = {"rx": None}
    engine = MotionDetectorEngine(hub, udp_sock_getter=lambda: udp_holder["rx"].sock if udp_holder["rx"] else None)
    if args.demo:
        engine.set_simulator(True)

    udp_rx = UDPListener("0.0.0.0", args.udp_port, engine, forward_to=fwd)
    udp_holder["rx"] = udp_rx
    udp_rx.start()

    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(engine, hub, args.udp_port))
    httpd.daemon_threads = True

    def _shutdown(_sig: int, _frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    print(f"ESP Motion Sense HTTP dashboard: http://{args.host}:{args.port}/", flush=True)
    print(f"ESP8266 UDP telemetry listener : udp://0.0.0.0:{args.udp_port}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        engine.stop()
        udp_rx.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
