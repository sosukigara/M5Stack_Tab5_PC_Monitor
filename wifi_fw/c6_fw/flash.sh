#!/usr/bin/env bash
# Flash the ESP32-C6 WiFi co-processor firmware over the Tab5's USB port.
# This must be done ONCE. The C6 runs the esp-hosted SDIO slave.
set -euo pipefail
cd "$(dirname "$0")"
esptool.py --chip esp32c6 write_flash 0x0 ESP32C6-WiFi-SDIO-Interface-V1.4.1-96bea3a_0x0.bin
