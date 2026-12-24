# Wi-Fi Wave Guard — Defensive Wi-Fi Baseline Monitor, Wave-Particle Visualizer & ESP8266 RF Hand-Wave Sensor

**Wi-Fi Wave Guard** is a zero-dependency Python 3 + HTML5 Canvas + ESP8266 Arduino project built using **only standard OS Wi-Fi scanning APIs** (`termux-wifi-scaninfo`, Android `cmd wifi`, and Arduino `WiFi.scanNetworks()` / `WiFi.RSSI()` — no monitor mode, no raw frame sniffing, and no external Python/Node packages).

It combines three defensive RF & wireless awareness capabilities in one modular suite:
1. **Defensive Wi-Fi Baseline & Rogue-AP Monitor (Termux / PC):** Scans nearby 2.4 GHz & 5 GHz Access Points (**BSSID, SSID, Band, Channel, Power dBm, ΔdB, WPA/WPA2/WPA3 Encryption**) and alerts on unauthorized BSSIDs, security downgrades (`OPEN`/`WEP`), or lookalike/typosquatted SSIDs against a trusted allowlist (`trusted_aps.json`).
2. **Real-Time Wave-Particle RF Field Visualizer (Native on Android Termux or PC):** Renders every detected AP as a live electromagnetic emitter generating propagating concentric wavefronts, a 2D constructive/destructive interference lattice, and glowing RF photon particle streams flowing into the central **`TABLET / ESP RX`** core.
3. **ESP8266 50 Hz RF Hand-Wave / Motion Disturbance Sensor:** An ESP8266 connected normally to your own 2.4 GHz Wi-Fi streams 50 Hz link RSSI telemetry over UDP (`:9876`). Waving your hand near the PCB antenna or crossing the Fresnel zone causes multipath RSSI dips (`2–10 dB`) that trigger `<60 ms` shockwaves, radial photon bursts, and motion alerts on your tablet screen (plus blinking the ESP8266 onboard LED).

---

## Repository Structure

```text
wifi-wave-guard/
├── README.md                                  # Installation, flashing & run guide
├── LICENSE                                    # MIT License
├── docs/
│   └── SCRIPTS.md                             # Detailed explanation of every script, firmware & DSP formula
├── firmware/
│   ├── build_firmware.sh                      # arduino-cli compiler script for ESP8266 .bin images
│   ├── esp_motion_sense/
│   │   └── esp_motion_sense.ino               # 50 Hz ESP8266 RSSI motion sensor + Setup AP + LED alert
│   └── esp_wifi_scanner/
│       └── esp_wifi_scanner.ino               # Standard WiFi.scanNetworks() 2.4 GHz AP + 20 Hz RSSI node
├── termux/
│   ├── wifi_guard_termux.py                   # Step 1: Termux CLI Wi-Fi scanner & rogue-AP baseline monitor
│   ├── start_guard.sh                         # One-command Termux bootstrap & launcher for Step 1
│   └── esp_termux_viewer.py                   # Lightweight Termux CLI live AP table & RSSI sparkline viewer
├── scanner/
│   └── wifi_scanner.py                        # PC-side wireless ADB Wi-Fi AP telemetry collector
├── visualizer/
│   ├── visualizer_server.py                   # Step 2: Native Termux/ADB Wave-Particle + ESP8266 UDP server
│   └── static/
│       ├── index.html                         # Wave-Particle RF Field & Defensive Anomaly UI
│       ├── app.css                            # Dark RF radar theme & shockwave toast styles
│       └── app.js                             # 60 fps Canvas wave/interference/photon engine + SSE client
└── esp_motion_server/
    ├── server.py                              # Dedicated 50 Hz RF Oscilloscope, 64-pt FFT & UDP relay server
    └── static/
        ├── index.html                         # Dedicated RF Motion Oscilloscope UI
        ├── app.css                            # Alert banner & responsive metrics grid
        └── app.js                             # Real-time RSSI oscilloscope + 0.5–15 Hz FFT renderer
```

For an in-depth breakdown of every script, class, detection rule, and signal-processing algorithm, see **[docs/SCRIPTS.md](docs/SCRIPTS.md)**.

---

## Manual Installation

### 1. Linux PC Prerequisites (Ubuntu / Debian)
All Python servers use the **Python 3.10+ standard library only** (zero `pip` packages required).

```bash
# Install Python 3, Git, curl, and ADB
sudo apt-get update
sudo apt-get install -y python3 git curl android-tools-adb

# Clone the repository
git clone https://github.com/allegorix/wifi-wave-guard.git
cd wifi-wave-guard
```

### 2. Optional: Install `arduino-cli` + ESP8266 Core (to Compile/Flash Firmware)

```bash
# Install arduino-cli into ~/.local/bin
mkdir -p ~/.local/bin
curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh | BINDIR=~/.local/bin sh
export PATH="$HOME/.local/bin:$PATH"

# Add ESP8266 board manager URL and install ESP8266 Arduino core
arduino-cli config init --overwrite
arduino-cli config add board_manager.additional_urls https://arduino.esp8266.com/stable/package_esp8266com_index.json
arduino-cli core update-index
arduino-cli core install esp8266:esp8266
```

### 3. Android Tablet Prerequisites (Termux)
1. Install **Termux** and **Termux:API** (from F-Droid / GitHub releases — both must come from the same signing source).
2. Enable **Location** on Android and grant **Location** permission to **Termux:API** (required by Android for `termux-wifi-scaninfo`).
3. Inside **Termux**, run once:
   ```bash
   termux-setup-storage
   pkg update -y && pkg install -y python termux-api
   ```

---

## Procedure to Run

### Part A — Step 1: Defensive Wi-Fi AP Scanner Inside Termux (Android Tablet)

1. Push the Termux scripts to your tablet (or clone the repo directly inside Termux with `pkg install git && git clone https://github.com/allegorix/wifi-wave-guard.git`):
   ```bash
   # Over ADB (USB or wireless ADB):
   adb push termux/wifi_guard_termux.py /sdcard/Download/wifi_guard_termux.py
   adb push termux/start_guard.sh /sdcard/Download/start_guard.sh
   ```
2. Inside **Termux**, enroll your own trusted home/office Wi-Fi AP into `~/wifi-guard/trusted_aps.json`:
   ```bash
   python /sdcard/Download/wifi_guard_termux.py --enroll --ssid "YourWiFiName"
   ```
3. Run the live CLI defensive monitor:
   ```bash
   python /sdcard/Download/wifi_guard_termux.py --interval 4
   ```
   - Displays live **`BSSID | SSID | BAND | CH | PWR | ΔdB | ENCRYPTION | STATUS`**.
   - Logs all scans to `~/wifi-guard/scans.jsonl` and anomaly alerts to `~/wifi-guard/alerts.jsonl`.

*(Alternatively, run Step 1 from your PC over wireless ADB without Termux:)*
```bash
python3 scanner/wifi_scanner.py --adb <TABLET_IP>:5555 --interval 4
```

---

### Part B — Step 2: Wave-Particle RF Field & Hand-Wave Visualizer (Native in Termux)

1. Push the visualizer folder to your tablet (or use your Termux git clone directly):
   ```bash
   adb shell mkdir -p /sdcard/Download/wifi_viz/static
   adb push visualizer/visualizer_server.py /sdcard/Download/wifi_viz/visualizer_server.py
   adb push visualizer/static/. /sdcard/Download/wifi_viz/static/
   ```
2. Start the visualizer server inside **Termux**:
   ```bash
   python /sdcard/Download/wifi_viz/visualizer_server.py --source termux --port 8844 --udp-port 9876
   ```
   *(To run the same visualizer from your Linux PC over ADB instead: `python3 visualizer/visualizer_server.py --source adb --adb <TABLET_IP>:5555 --port 8844 --udp-port 9876`.)*
3. Open Chrome on your tablet to:
   ```text
   http://127.0.0.1:8844/
   ```
4. Use the toolbar to switch between **`Wave + Particle`**, **`Waves`**, and **`Particles`**, tap any AP emitter node to inspect or **Trust/Untrust** it, or tap **`Test Anomaly`** to preview a defensive rogue-AP alert wave.

---

### Part C — ESP8266 50 Hz RF Hand-Wave Motion Sensor

1. **Compile the ESP8266 firmware:**
   ```bash
   chmod +x firmware/build_firmware.sh
   ./firmware/build_firmware.sh esp_motion_sense esp8266:esp8266:nodemcuv2
   ```
   *(Produces `firmware/build/esp_motion_sense/esp_motion_sense.ino.bin`.)*

2. **Flash the ESP8266:**
   - **Via Linux PC USB (`/dev/ttyUSB0`):**
     ```bash
     arduino-cli upload -p /dev/ttyUSB0 --fqbn esp8266:esp8266:nodemcuv2 firmware/esp_motion_sense
     ```
   - **Or via Android USB-OTG** (e.g., push `esp_motion_sense.ino.bin` to `/sdcard/Download/` and flash at offset `0x0`).

3. **One-time Wi-Fi Setup on the ESP8266:**
   - Power the ESP8266 via USB. On first boot, it starts a temporary setup AP named **`ESP-Motion-Setup`**.
   - Connect your tablet/phone to **`ESP-Motion-Setup`**, open **`http://192.168.4.1/`**, and enter:
     - **Wi-Fi SSID & Password:** your **2.4 GHz** home router *(ESP8266 is 2.4 GHz only)*
     - **Visualizer Server IP:** your **tablet IP** (e.g. `192.168.1.16` to stream directly to Termux's Wave-Particle Visualizer) or your **PC IP** (e.g. `192.168.1.13` to stream to the PC server)
   - Tap **Save & Reboot** and reconnect your tablet to your home Wi-Fi.

4. **Detect Hand Waves Live:**
   - In the Wave-Particle Visualizer (`http://127.0.0.1:8844/`), verify the top-left pill shows **`● ESP8266 -XX dBm · 50 Hz`**.
   - Tap **`Calibrate`** (keep still for 4 seconds) to lock in your quiet room noise floor (`MAD σ`).
   - Wave your hand directly over the ESP8266's zigzag PCB antenna — golden shockwave ripples, a radial photon starburst, and **`⚡ HAND / RF WAVE DISTURBANCE`** will fire immediately on screen!

5. **Optional — Dedicated PC Oscilloscope + UDP Relay to Tablet:**
   If your ESP8266 points at your PC IP (`192.168.1.13:9876`), run `esp_motion_server/server.py` with `--forward` to view BOTH the 50 Hz oscilloscope/FFT on `:8790` AND live shockwaves on your tablet at `:8844`:
   ```bash
   python3 esp_motion_server/server.py --host 0.0.0.0 --port 8790 --udp-port 9876 --forward <TABLET_IP>:9876
   ```

---

## Troubleshooting

- **`termux-wifi-scaninfo` returns empty `[]`:** Enable Android **Location**, grant **Location** permission to **Termux:API**, and verify both Termux & Termux:API were installed from F-Droid/GitHub (not mixed with Google Play).
- **ESP8266 won't join Wi-Fi:** Confirm you selected a **2.4 GHz** SSID (ESP8266 hardware cannot see 5 GHz bands).
- **Wireless ADB quick setup (optional):** With USB debugging authorized, run `adb tcpip 5555` and `adb connect <TABLET_IP>:5555`, then unplug USB.
