#!/usr/bin/env bash
set -euo pipefail

SKETCH_NAME="${1:-esp_motion_sense}"
FQBN="${2:-esp8266:esp8266:nodemcuv2}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
SKETCH="$ROOT/$SKETCH_NAME"
OUT="$ROOT/build/$SKETCH_NAME"

if [ ! -d "$SKETCH" ]; then
  echo "Usage: $0 [esp_motion_sense|esp_wifi_scanner] [fqbn]"
  exit 1
fi

mkdir -p "$OUT"
echo "Compiling $SKETCH for $FQBN..."
arduino-cli compile --fqbn "$FQBN" --output-dir "$OUT" "$SKETCH"
ls -lh "$OUT"/*.bin
