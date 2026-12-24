#!/data/data/com.termux/files/usr/bin/bash
set -e
echo "=== Checking Termux packages (python + termux-api) ==="
if ! command -v python >/dev/null 2>&1 || ! command -v termux-wifi-scaninfo >/dev/null 2>&1; then
  pkg update -y && pkg install -y python termux-api
fi
echo "=== Enrolling trusted baseline (Airtel_alan_8063) ==="
python /sdcard/Download/wifi_guard_termux.py --enroll --ssid "Airtel_alan_8063" || true
echo "=== Starting Live Defensive Wi-Fi Guard ==="
exec python /sdcard/Download/wifi_guard_termux.py --interval 4
