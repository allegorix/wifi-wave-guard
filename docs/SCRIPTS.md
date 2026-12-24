# Script & Firmware Architecture Reference

This document explains every script, firmware file, detection rule, and signal-processing algorithm in **Wi-Fi Wave Guard**.

---

## 1. ESP8266 Arduino Firmware

### `firmware/esp_motion_sense/esp_motion_sense.ino`
**Purpose:** Turns any ESP8266 board (NodeMCU v2, Wemos D1 Mini, ESP-12E/F) into a 50 Hz link-RSSI RF disturbance sensor using normal Wi-Fi client mode.
- **How it works:**
  - Disables Wi-Fi modem sleep (`WiFi.setSleepMode(WIFI_NONE_SLEEP)`) so the 2.4 GHz radio stays continuously responsive.
  - Every `20 ms` (`50 Hz`), sends a compact UDP JSON packet (`{"node":"esp8266-1","seq":...,"ms":...,"rssi":-38,"ch":1}`) to the configured server IP on port `9876`. Each transmitted UDP frame receives a real 802.11 ACK from your router, refreshing `WiFi.RSSI()` continuously.
  - Also prints CSV (`RSSI,<ms>,<seq>,<rssi>,<ch>`) over `115200` baud USB serial and accepts serial commands (`STATUS`, `RESET`, `SET ssid|pass|ip|node`).
  - Listens for UDP `"ALERT"` feedback packets from the server and lights `LED_BUILTIN` whenever motion/disturbance is detected.
  - **EEPROM Config & Setup AP:** Stores Wi-Fi SSID, password, target IP, port, and node name under magic `0x4D534E53`. If unconfigured or unable to join Wi-Fi within 15 seconds, automatically launches the `ESP-Motion-Setup` AP with a web form at `http://192.168.4.1/`.

### `firmware/esp_wifi_scanner/esp_wifi_scanner.ino`
**Purpose:** Combines standard 2.4 GHz AP scanning (`WiFi.scanNetworks(true, true)`) with 20 Hz link-RSSI streaming.
- **How it works:**
  - Uses the exact same EEPROM layout (`0x4D534E53`) and `ESP-Motion-Setup` portal as `esp_motion_sense.ino`.
  - Runs an asynchronous `WiFi.scanNetworks()` every `3.5 s` and transmits `scan_begin`, per-AP (`bssid`, `ssid`, `ch`, `rssi`, `enc`), and `scan_end` JSON messages to BOTH the configured target IP and the LAN subnet broadcast address on UDP `:9876`.
  - Streams `type: "rssi"` packets at 20 Hz between scans.

### `firmware/build_firmware.sh`
**Purpose:** Convenience wrapper around `arduino-cli compile` supporting both `esp_motion_sense` and `esp_wifi_scanner` for any ESP8266 FQBN (defaults to `esp8266:esp8266:nodemcuv2`). Outputs `.bin` images into `firmware/build/<sketch>/`.

---

## 2. Termux & ADB Scanners (Step 1)

### `termux/wifi_guard_termux.py`
**Purpose:** Termux-native CLI defensive Wi-Fi AP scanner and Rogue-AP / Baseline Anomaly detector.
- **Data Sources (`--source auto|termux|esp8266|cmd`):**
  - `termux`: Calls `termux-wifi-scaninfo` (Android `WifiManager.getScanResults()` JSON).
  - `cmd`: Calls Android `cmd wifi start-scan` + `cmd wifi list-scan-results`.
  - `esp8266`: Listens on UDP `:9876` for `esp_wifi_scanner.ino` AP JSON packets.
- **Defensive Baseline Rules (`evaluate_baseline`):**
  - Loads allowlist from `~/wifi-guard/trusted_aps.json` (created via `--enroll [--ssid NAME]`).
  - **`ALERT:ROGUE_BSSID` (HIGH):** A trusted SSID is broadcast by an unknown BSSID (MAC address not in the allowlist).
  - **`ALERT:DOWNGRADE` (CRITICAL):** A trusted SSID advertises weaker security than `min_encryption` in policy (ranked `OPEN < WEP < WPA-PSK < WPA/WPA2-PSK < WPA2-PSK < WPA2/WPA3 < WPA3-SAE`).
  - **`ALERT:LOOKALIKE` (HIGH):** An untrusted SSID has Levenshtein edit distance `<= 2` (or whitespace/case variation) from a trusted SSID.
- **Outputs:** Live ANSI terminal table + NDJSON logs at `~/wifi-guard/scans.jsonl` and `~/wifi-guard/alerts.jsonl`.

### `termux/start_guard.sh`
**Purpose:** One-command Termux bootstrapper that installs `python` and `termux-api` if missing, enrolls the home AP baseline, and launches `wifi_guard_termux.py --interval 4`.

### `termux/esp_termux_viewer.py`
**Purpose:** Minimal standalone Termux UDP `:9876` terminal viewer for `esp_wifi_scanner.ino` / `esp_motion_sense.ino`. Renders a Unicode RSSI sparkline (`▁▂▃▄▅▆▇█`), wave-disturbance flag (`|ΔdB| >= 3.0`), and live AP table.

### `scanner/wifi_scanner.py`
**Purpose:** Linux PC-side Step 1 collector that invokes `adb -s <target> shell cmd wifi start-scan` and `cmd wifi list-scan-results` over USB or wireless ADB, parses frequency→channel/band, capability flags→WPA2/WPA3/cipher, prints a live table with `ΔdB`, and appends NDJSON to `data/scans.jsonl`.

---

## 3. Wave-Particle Visualizer (Step 2)

### `visualizer/visualizer_server.py`
**Purpose:** Self-contained HTTP + SSE server (`:8844`) + UDP ESP8266 hand-wave listener (`:9876`) designed to run natively inside Termux on Android (or on Linux PC via `--source adb`).
- **Key Classes:**
  - `WifiGuardEngine`: Polls `termux-wifi-scaninfo` (or ADB `cmd wifi`), evaluates baseline allowlist rules, maintains per-BSSID 45-sample RSSI history, and supports runtime trust/untrust (`POST /api/trust`, `/api/untrust`, `/api/enroll-all`) and synthetic anomaly preview (`POST /api/test-rogue`).
  - `EspWaveSensor`: Listens on UDP `0.0.0.0:9876` for 20–50 Hz ESP8266 RSSI packets and runs the low-latency RF disturbance detector:
    - **Fast EMA smoothing:** `α = 0.45`
    - **Outlier-immune baseline:** 10%-trimmed rolling mean updated only while quiet
    - **Robust quiet calibration:** `σ = 1.4826 × MAD(samples)` over 4 seconds (`POST /api/wave/calibrate`)
    - **3-component disturbance score:**
      $$\text{score} = 0.45 \frac{|\Delta\text{dB}|}{\sigma} + 0.35 \frac{1.6\,\sigma_{\text{short}}}{\sigma} + 0.20 \frac{0.9\,|x_t - x_{t-2}|}{\sigma}$$
    - **Snappy hysteresis:** Triggers in 2 samples (`~40 ms`), resets after 7 quiet samples (`~140 ms`), and echoes UDP `"ALERT"` back to the ESP8266 LED.
  - `SSEHub`: Enables `TCP_NODELAY` on SSE sockets to eliminate Nagle buffering delay over Wi-Fi and pushes `event: scan` and `event: wave`.

### `visualizer/static/{index.html, app.css, app.js}`
**Purpose:** 60 fps HTML5 Canvas Wave-Particle RF Field Visualizer.
- **Wave Layer:** Renders concentric expanding RF wavefronts per AP (faster/tighter wavelength for `5 GHz`, broader for `2.4 GHz`) plus a real-time 2D wave-interference superposition lattice across the field. Anomaly APs radiate jagged crimson waves.
- **Particle Layer:** Emits luminous photon particles from each AP along sinusoidally modulated trajectories into the central **`TABLET / ESP RX`** core, triggering halo impact ripples on arrival.
- **ESP8266 Hand-Wave Integration:** Displays the live ESP8266 pill (`dBm`, `ΔdB`, `Score`, `Hz`), overlays the live 50 Hz gold RSSI trace in the bottom timeline strip, and fires expanding golden shockwave rings + a radial photon starburst + **`⚡ HAND / RF WAVE DISTURBANCE`** banner whenever hand-wave interference triggers.

---

## 4. Dedicated ESP8266 Oscilloscope & UDP Relay

### `esp_motion_server/server.py` + `esp_motion_server/static/`
**Purpose:** Standalone 50 Hz RF RSSI Oscilloscope, 64-point pure-Python Cooley-Tukey FFT fading-cadence analyzer (`0.5–15 Hz` human walking/waving band), built-in multipath simulator (`--demo`), and UDP packet forwarder (`--forward <IP:PORT>`).
- Use `--forward <TABLET_IP>:9876` when your ESP8266 targets your PC IP so both the PC Oscilloscope (`:8790`) and your Tablet's Termux Wave-Particle Visualizer (`:8844`) receive live 50 Hz packets simultaneously.
