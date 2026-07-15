# M5Stack Tab5 PC Monitor

<div align="center">

![M5Stack Tab5](https://img.shields.io/badge/M5Stack-Tab5%20P4-00BFFF?style=for-the-badge&logo=espressif&logoColor=white)
![ESP32-P4](https://img.shields.io/badge/ESP32-P4-FF6600?style=for-the-badge&logo=espressif&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![C++](https://img.shields.io/badge/C++-Arduino-00599C?style=for-the-badge&logo=cplusplus&logoColor=white)
![PlatformIO](https://img.shields.io/badge/PlatformIO-IDE-FF6600?style=for-the-badge&logo=platformio&logoColor=white)

**USB-C 一本で PC の画面を M5Stack Tab5 にワイヤレスミラーリング！**

</div>

---

## 機能

- **リアルタイム画面ミラーリング** — PC の画面を M5Stack Tab5 に USB-C 一本で表示
- **1280x720 フル解像度** — M5Stack Tab5 P4 のディスプレイを最大活用
- **JPEG圧縮ストリーミング** — 高効率なJPEG圧縮でUSBシリアル転送
- **設定可能なFPS/品質** — `--fps` と `--quality` で画質とパフォーマンスを調整
- **自動ポート検出** — M5Stack 接続を自動認識
- **クロスプラットフォーム** — Linux / macOS / Windows

## ハードウェア要件

| コンポーネント | 説明 |
|---------------|------|
| M5Stack Tab5 P4 | ESP32-P4 搭載、1280x720 ディスプレイ |
| USB-C ケーブル | データ通信対応（給電+通信を1本で） |
| ホストPC | Python 3.10+ 環境（Linux / macOS / Windows） |

## クイックスタート

### 1. ファームウェア書き込み

```bash
pio run --target upload
```

### 2. ホストセットアップ

```bash
# 自動セットアップ＆実行
./run.sh

# または手動:
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. 実行

```bash
# デフォルト（自動ポート検出）
./run.sh

# カスタム設定
./run.sh --port /dev/ttyACM0 --quality 85 --fps 30
```

## オプション

| 引数 | 省略形 | デフォルト | 説明 |
|------|--------|-----------|------|
| `--port` | `-p` | 自動検出 | シリアルポート |
| `--quality` | `-q` | `80` | JPEG品質 (1-100) |
| `--fps` | `-f` | `60` | 目標FPS |
| `--baud` | `-b` | `1500000` | ボーレート |

## アーキテクチャ

```
┌─────────────────┐     USB-C (給電+通信)     ┌──────────────────────┐
│  ホストPC        │ ──────────────────────▶ │  M5Stack Tab5 P4     │
│  (Python)       │    1.5M baud serial     │  (ESP32-P4)          │
│                  │                         │                      │
│  1. 画面キャプチャ │                         │  1. シリアル受信      │
│  2. 1280x720変換 │                         │  2. JPEGデコード     │
│  3. JPEG圧縮     │                         │  3. LCD描画          │
│  4. シリアル送信   │                         │                      │
└─────────────────┘                         └──────────────────────┘
```

### 通信プロトコル

```
[HEADER:4B][SEQ:2B][SIZE:4B][JPEG_DATA]

HEADER: 0xAA 0xBB 0xCC 0xDD（同期）
SEQ:    uint16 シーケンス番号（big-endian）
SIZE:   uint32 ペイロードサイズ（big-endian）
JPEG:   JPEG圧縮画面データ
```

## プロジェクト構成

```
M5Stack_Tab5_PC_Monitor/
├── host_monitor.py       # PC側ホストアプリ
├── run.sh                # セットアップ＆実行
├── requirements.txt      # Python依存関係
├── benchmark_test.py     # ベンチマーク
├── platformio.ini        # PlatformIO設定
├── src/
│   └── main.cpp          # M5Stackファームウェア
└── .omo/
    └── plans/            # 開発計画
```

## 技術スタック

| レイヤー | 技術 |
|----------|------|
| ホスト言語 | Python 3.10+ |
| 画面キャプチャ | [mss](https://github.com/BoboTiG/python-mss) |
| 画像圧縮 | Pillow / PyTurboJPEG |
| シリアル通信 | pyserial (USB-CDC) |
| M5Stack FW | C++ / Arduino + M5Unified |
| M5Stack HW | ESP32-P4, 1280x720 LCD |

## ベンチマーク

```bash
python benchmark_test.py
```

## ライセンス

MIT License - [LICENSE](LICENSE)
