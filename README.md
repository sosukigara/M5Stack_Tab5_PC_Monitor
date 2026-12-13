# M5Stack Tab5 PC Monitor

<div align="center">

![M5Stack Tab5](https://img.shields.io/badge/M5Stack-Tab5%20P4-00BFFF?style=for-the-badge&logo=espressif&logoColor=white)
![ESP32-P4](https://img.shields.io/badge/ESP32-P4-FF6600?style=for-the-badge&logo=espressif&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![ESP-IDF](https://img.shields.io/badge/ESP--IDF-v5.5-E7352C?style=for-the-badge&logo=espressif&logoColor=white)

**Mirror your PC screen to an M5Stack Tab5 wirelessly over WiFi (or via USB-C)!**

</div>

---

## Features

- **Wireless WiFi Mirroring (Recommended)** — Tab5 acts as a SoftAP and receives frames over TCP push (3–5x higher bandwidth than USB CDC)
- **USB-C Fallback** — Also works over USB CDC serial
- **Full 1280×720 Resolution** — Uses the full M5Stack Tab5 P4 display
- **Hardware JPEG Decode + PPA Rotation** — Uses the ESP32-P4 built-in MJPEG decoder and PPA 90° hardware rotation for low-latency rendering
- **Fast Host & Device Pipeline** — C-speed `binascii.crc_hqx` on host, table-driven CRC16 on ESP32-P4, zero-copy `BGRX` PyTurboJPEG encoding, and adaptive frame-size capping so complex frames never drop the connection
- **Latest-Frame-Wins** — Stale queued frames are discarded on both host and device to keep latency bounded
- **CRC16 Integrity Check** — Detects and drops corrupted frames cleanly
- **Tunable FPS & Quality** — Adjust `--fps`, `--quality`, `--subsampling`, and `--monitor` on the fly

## Hardware Requirements

| Component | Description |
|-----------|-------------|
| M5Stack Tab5 P4 | ESP32-P4 + ESP32-C6 (WiFi), 1280×720 display |
| USB-C Cable | Data-capable cable for initial flashing, power, or USB serial mode |
| Host PC | Python 3.10+ (Linux / macOS / Windows) |

## Flashing Firmware

### WiFi Firmware (ESP-IDF, Recommended)

```bash
# 1. Flash ESP32-C6 WiFi co-processor firmware (first time only)
cd wifi_fw/c6_fw
./flash.sh          # esptool.py --chip esp32c6 write_flash 0x0 ...

# 2. Build and flash ESP32-P4 main application
cd wifi_fw
source <ESP-IDF>/export.sh
idf.py -p /dev/ttyACM0 flash
```

> **Note**: Pinout follows the official M5Stack Tab5 schematic (C6 reset = GPIO15 / active-LOW).
> The C6 binary is M5Stack's official `ESP32C6-WiFi-SDIO-Interface-V1.4.1`.

### USB Serial Firmware (PlatformIO / Arduino)

```bash
pio run --target upload
```

## Host Setup

```bash
# Automatic setup & launch
./run.sh

# Or manual setup:
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

> For maximum encoding speed, install `libturbojpeg` (`sudo apt install libturbojpeg0` on Ubuntu/Debian or `brew install jpeg-turbo` on macOS). `./run.sh` installs it automatically.

## Usage

```bash
# WiFi (default): connect your PC to the Tab5 SoftAP, then stream over TCP
./run.sh
./run.sh --quality 80 --fps 30
./run.sh --quality 75 --subsampling 420 --fps 30   # Higher FPS over WiFi

# Select a specific monitor (0 = all monitors, 1 = primary, 2 = secondary, ...)
./run.sh --monitor 2

# USB Serial fallback
./run.sh --port /dev/ttyACM0
```

> Tab5 SoftAP defaults to SSID `Tab5-PCMonitor` (open network; configurable in `wifi_fw/main/Kconfig.projbuild`).
> Once your PC joins this AP, the host automatically connects to `192.168.4.1:5000`.

## Options

| Flag | Short | Default | Description |
|------|-------|---------|-------------|
| `--transport` | `-t` | `tcp` | Transport mode: `tcp` (WiFi) or `serial` (USB CDC) |
| `--ip` | | `192.168.4.1` | Tab5 SoftAP IP address |
| `--port` | `-p` | auto-detect | Serial port (e.g. `/dev/ttyACM0`; forces `serial`) |
| `--quality` | `-q` | `80` | JPEG quality (1–100) |
| `--fps` | `-f` | `30` | Target max FPS (`0` = uncapped) |
| `--baud` | `-b` | `1500000` | Serial baud rate |
| `--subsampling` | | `444` | JPEG chroma subsampling (`444` sharp text / `422` / `420` highest FPS) |
| `--width` / `--height` | | `1280` / `720` | Output capture resolution |
| `--monitor` | `-m` | `1` | Monitor index to capture (`0` = all, `1` = primary) |
| `--max-frame-kb` | | `240` (TCP) / `480` (Serial) | Max JPEG size in KB before stepping down quality (`0` = disable) |
| `--stats-interval` | | `5.0` | Print live FPS/bandwidth stats every N seconds (`0` = disable) |

## Architecture

```
┌──────────────────────┐     WiFi (SoftAP)      ┌──────────────────────────────┐
│  Host PC (Python)    │  ──────────────────▶   │  M5Stack Tab5 P4 (ESP32-P4)  │
│                      │  TCP 192.168.4.1:5000  │                              │
│  1. Screen capture   │                        │  1. TCP receive (via C6 SDIO)│
│  2. Resize 1280x720  │                        │  2. Table-driven CRC16 check │
│  3. TurboJPEG encode │                        │  3. Latest-frame-wins queue  │
│  4. C-speed CRC16    │                        │  4. HW MJPEG decode (RGB565) │
│  5. TCP push         │                        │  5. PPA 90° rotate -> LCD    │
└──────────────────────┘                        └──────────────────────────────┘
```

### Wire Protocol (v2)

```
[MAGIC:4B][VER:1B][SEQ:2B][SIZE:4B][CRC16:2B][JPEG_DATA]

MAGIC: 0xAA 0xBB 0xCC 0xDD (sync bytes)
VER:   0x02
SEQ:   uint16 sequence number (big-endian)
SIZE:  uint32 payload size in bytes (big-endian)
CRC16: CRC-16/CCITT-FALSE over (VER + SEQ + SIZE + PAYLOAD)
JPEG:  JPEG-compressed frame payload
```

## Project Structure

```
M5Stack_Tab5_PC_Monitor/
├── host_monitor.py       # Host streaming app (TCP & USB serial)
├── run.sh                # Automatic venv setup and launcher
├── requirements.txt      # Python dependencies
├── benchmark_test.py     # Throughput benchmark (protocol v2)
├── platformio.ini        # PlatformIO config for USB serial firmware
├── src/
│   └── main.cpp          # USB serial firmware (Arduino / M5Unified)
└── wifi_fw/              # WiFi firmware (ESP-IDF v5.5)
    ├── main/             # main.c, board_m5stack_tab5.c, Kconfig.projbuild
    ├── c6_fw/            # ESP32-C6 co-processor binary + flash.sh
    └── sdkconfig.defaults
```

## Tech Stack

| Layer | Technology |
|-------|------------|
| Host Language | Python 3.10+ |
| Screen Capture | [mss](https://github.com/BoboTiG/python-mss) |
| JPEG Encoding | PyTurboJPEG / Pillow |
| WiFi Transport | TCP + `esp_hosted` (ESP32-C6 over 4-bit 40 MHz SDIO) |
| USB Transport | pyserial (USB-CDC) |
| WiFi Firmware | C / ESP-IDF v5.5 + `esp_hosted` 1.4.0 + `esp_wifi_remote` 0.8.5 |
| USB Firmware | C++ / Arduino + M5Unified |
| Hardware | M5Stack Tab5 (ESP32-P4, ESP32-C6, 1280×720 MIPI-DSI LCD) |

## Benchmark

```bash
# WiFi (TCP)
python benchmark_test.py --transport tcp --duration 10

# USB Serial
python benchmark_test.py --transport serial --port /dev/ttyACM0
```

## License

MIT License — see [LICENSE](LICENSE).
