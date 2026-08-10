# M5Stack Tab5 PC Monitor

<div align="center">

![M5Stack Tab5](https://img.shields.io/badge/M5Stack-Tab5%20P4-00BFFF?style=for-the-badge&logo=espressif&logoColor=white)
![ESP32-P4](https://img.shields.io/badge/ESP32-P4-FF6600?style=for-the-badge&logo=espressif&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![ESP-IDF](https://img.shields.io/badge/ESP--IDF-v5.5-E7352C?style=for-the-badge&logo=espressif&logoColor=white)

**PC の画面を M5Stack Tab5 にワイヤレス(または USB-C)ミラーリング！**

</div>

---

## 機能

- **WiFi ワイヤレスミラーリング(推奨)** — Tab5 が SoftAP になり、TCP push で映像を配信 (USB の 3〜5 倍の帯域)
- **USB-C フォールバック** — USB CDC シリアルでも表示可能
- **1280x720 フル解像度** — M5Stack Tab5 P4 のディスプレイを最大活用
- **JPEG ハードウェアデコード** — ESP32-P4 内蔵 MJPEG デコーダ + PPA 90° 回転で軽量描画
- **設定可能な FPS/品質** — `--fps` と `--quality` で画質とパフォーマンスを調整
- **最新フレーム優先** — 処理が追いつかない場合、古いフレームは自動破棄
- **CRC16 検証** — 破損フレームを検出して破棄

## ハードウェア要件

| コンポーネント | 説明 |
|---------------|------|
| M5Stack Tab5 P4 | ESP32-P4 + ESP32-C6 (WiFi) 搭載、1280x720 ディスプレイ |
| USB-C ケーブル | 初回ファーム書き込み + 給電用 (データ通信対応) |
| ホストPC | Python 3.10+ 環境 (Linux / macOS / Windows) |

## ファームウェアの書き込み

### WiFi ファームウェア (ESP-IDF)

```bash
# 1. ESP32-C6 コプロセッサ用ファーム(初回のみ)
cd wifi_fw/c6_fw
./flash.sh          # esptool.py --chip esp32c6 write_flash 0x0 ...

# 2. ESP32-P4 アプリ本体
cd wifi_fw
source <ESP-IDF>/export.sh
idf.py -p /dev/ttyACM0 flash
```

> **注意**: 配線は M5Stack 公式に準拠 (C6 リセット = GPIO15 / アクティブ-LOW)。
> C6 ファームは M5Stack 公式バイナリ `ESP32C6-WiFi-SDIO-Interface-V1.4.1` を使用。

### USB シリアル ファームウェア (Arduino)

```bash
pio run --target upload
```

## ホストセットアップ

```bash
# 自動セットアップ＆実行
./run.sh

# または手動:
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 実行

```bash
# WiFi (デフォルト): Tab5 の SoftAP に接続後、TCP で映像を push
./run.sh
./run.sh --quality 85 --fps 30

# USB シリアル
./run.sh --port /dev/ttyACM0
```

> Tab5 の SoftAP: SSID `Tab5-PCMonitor` (パスワードなし、`wifi_fw/main/Kconfig.projbuild` で変更可)。
> PC をこの AP に接続すると `192.168.4.1:5000` に自動で TCP 接続します。

## オプション

| 引数 | 省略形 | デフォルト | 説明 |
|------|--------|-----------|------|
| `--transport` | `-t` | `tcp` | 転送方式: `tcp` (WiFi) / `serial` (USB) |
| `--ip` | | `192.168.4.1` | Tab5 SoftAP の IP |
| `--port` | `-p` | 自動検出 | シリアルポート (指定で serial 強制) |
| `--quality` | `-q` | `80` | JPEG品質 (1-100) |
| `--fps` | `-f` | `30` | 目標FPS |
| `--baud` | `-b` | `1500000` | シリアル ボーレート |
| `--subsampling` | | `444` | JPEG クロマサブサンプリング (444/422/420) |
| `--width` / `--height` | | `1280x720` | キャプチャ解像度 |

## アーキテクチャ

```
┌─────────────────┐     WiFi (SoftAP)      ┌──────────────────────────┐
│  ホストPC        │  ──────────────────▶  │  M5Stack Tab5 P4         │
│  (Python)       │  TCP 192.168.4.1:5000  │  (ESP32-P4)              │
│                 │                        │                          │
│  1. 画面キャプチャ│                        │  1. TCP受信 (C6経由)     │
│  2. 1280x720変換 │                        │  2. CRC16検証            │
│  3. JPEG圧縮     │                        │  3. HW MJPEGデコード     │
│  4. TCP push     │                        │  4. PPA 90°回転          │
└─────────────────┘                        │  5. LCD描画 (720x1280)   │
                                           └──────────────────────────┘
```

### 通信プロトコル (v2)

```
[MAGIC:4B][VER:1B][SEQ:2B][SIZE:4B][CRC16:2B][JPEG_DATA]

MAGIC: 0xAA 0xBB 0xCC 0xDD（同期）
VER:   0x02
SEQ:   uint16 シーケンス番号（big-endian）
SIZE:  uint32 ペイロードサイズ（big-endian）
CRC16: CRC-16/CCITT-FALSE（VER+SEQ+SIZE+PAYLOAD に対して計算）
JPEG:  JPEG圧縮画面データ
```

## プロジェクト構成

```
M5Stack_Tab5_PC_Monitor/
├── host_monitor.py       # PC側ホストアプリ (TCP/serial両対応)
├── run.sh                # セットアップ＆実行
├── requirements.txt      # Python依存関係
├── benchmark_test.py     # スループットベンチマーク (v2プロトコル)
├── platformio.ini        # Arduinoファーム設定
├── src/
│   └── main.cpp          # USBシリアル用ファームウェア (Arduino)
├── wifi_fw/              # WiFi用ファームウェア (ESP-IDF)
│   ├── main/             # main.c / board_m5stack_tab5.c (音声除去版)
│   ├── c6_fw/            # C6コプロセッサ用ファーム + flash.sh
│   └── build/            # ビルド成果物 (tab5_pc_monitor_wifi.bin)
└── .omo/
    └── plans/            # 開発計画
```

## 技術スタック

| レイヤー | 技術 |
|----------|------|
| ホスト言語 | Python 3.10+ |
| 画面キャプチャ | [mss](https://github.com/BoboTiG/python-mss) |
| 画像圧縮 | Pillow / PyTurboJPEG |
| 通信 (WiFi) | TCP + esp_hosted (ESP32-C6 SDIO) |
| 通信 (USB) | pyserial (USB-CDC) |
| WiFiファーム | C / ESP-IDF v5.5 + esp_hosted 1.4.0 + esp_wifi_remote 0.8.5 |
| USBファーム | C++ / Arduino + M5Unified |
| M5Stack HW | ESP32-P4, ESP32-C6, 1280x720 LCD |

## ベンチマーク

```bash
# WiFi (TCP)
python benchmark_test.py --transport tcp --duration 10

# USB シリアル
python benchmark_test.py --transport serial --port /dev/ttyACM0
```

## ライセンス

MIT License - [LICENSE](LICENSE)
