#!/usr/bin/env python3
"""
M5Stack Tab5 PC Monitor Host — v2
==================================
Screen capture + JPEG encode + streaming to M5Stack Tab5.

Transports
----------
* tcp    (default): WiFi — push frames to Tab5's TCP server (AP: 192.168.4.1:5000)
* serial           : USB CDC — legacy serial path (HWCDC on Tab5)

Protocol v2 (both transports)
-----------------------------
  [MAGIC 4B 0xAA 0xBB 0xCC 0xDD][VER 1B 0x02][SEQ u16 BE][SIZE u32 BE][CRC16 u16 BE][PAYLOAD]
  CRC16 = CRC-16/CCITT-FALSE over (SEQ + SIZE + PAYLOAD)

Pipeline (3 stages, latest-wins)
--------------------------------
  capture thread -> raw_queue(1) -> encoder thread -> jpeg_queue(1) -> main(sender)
  Stale frames are discarded instead of accumulating — keeps latency bounded.
"""

import sys
import time
import struct
import socket
import argparse
import threading
from io import BytesIO
from collections import deque

import mss
from PIL import Image

try:
    import numpy as np
except ImportError:
    np = None

MAGIC = bytes([0xAA, 0xBB, 0xCC, 0xDD])
VERSION = 0x02
SEQ_MAX = 0xFFFF
TCP_PORT = 5000
TCP_HOST_DEFAULT = "192.168.4.1"  # Tab5 SoftAP gateway

# ---------------------------------------------------------------------------
# CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection, no xorout)
# ---------------------------------------------------------------------------
_CRC_TABLE = []
for _i in range(256):
    _crc = _i << 8
    for _ in range(8):
        _crc = ((_crc << 1) ^ 0x1021) & 0xFFFF if _crc & 0x8000 else (_crc << 1) & 0xFFFF
    _CRC_TABLE.append(_crc)


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ _CRC_TABLE[((crc >> 8) ^ b) & 0xFF]
    return crc


def build_frame(seq: int, payload: bytes) -> bytes:
    head = struct.pack(">BHI", VERSION, seq, len(payload))
    crc = crc16(head + payload)
    return MAGIC + head + struct.pack(">H", crc) + payload


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------
class TcpTransport:
    """Push frames to the Tab5 TCP server. Reconnects with backoff."""

    def __init__(self, host, port, timeout=5.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = None

    def connect(self):
        self.close()
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(self.timeout)
        print(f"TCP connected: {self.host}:{self.port} (TCP_NODELAY on)")

    def send(self, data: bytes) -> bool:
        if self.sock is None:
            self.connect()
        try:
            self.sock.sendall(data)
            return True
        except OSError:
            return False

    def reconnect(self):
        delay = 0.5
        while True:
            try:
                self.connect()
                return
            except OSError as e:
                print(f"TCP connect failed ({e}); retrying in {delay:.0f}s...")
                time.sleep(delay)
                delay = min(delay * 2, 10.0)

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


class SerialTransport:
    """Legacy USB CDC path."""

    def __init__(self, port, baud, write_timeout=2.0):
        import serial
        self.ser = serial.Serial(port, baudrate=baud, timeout=1.0,
                                 write_timeout=write_timeout)
        print(f"Serial opened: {port} @ {baud} baud (write_timeout={write_timeout}s)")

    def send(self, data: bytes) -> bool:
        try:
            self.ser.write(data)
            self.ser.flush()
            return True
        except Exception as e:
            print(f"Serial write error: {e}")
            return False

    def reconnect(self):
        print("Serial connection lost; host process will keep retrying frames.")
        time.sleep(2.0)

    def close(self):
        self.ser.close()


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------
class BenchmarkStats:
    def __init__(self):
        self.lock = threading.Lock()
        self.encode_times = deque(maxlen=120)
        self.send_times = deque(maxlen=120)
        self.frame_sizes = deque(maxlen=120)
        self.dropped_frames = 0
        self.total_frames = 0
        self.start_time = time.time()

    def log_encode(self, seconds):
        with self.lock:
            self.encode_times.append(seconds * 1000)

    def log_send(self, seconds):
        with self.lock:
            self.send_times.append(seconds * 1000)

    def log_frame_size(self, size):
        with self.lock:
            self.frame_sizes.append(size)

    def log_drop(self):
        with self.lock:
            self.dropped_frames += 1

    def log_frame(self):
        with self.lock:
            self.total_frames += 1

    def report(self):
        with self.lock:
            avg_encode = sum(self.encode_times) / len(self.encode_times) if self.encode_times else 0
            avg_send = sum(self.send_times) / len(self.send_times) if self.send_times else 0
            avg_size = sum(self.frame_sizes) / len(self.frame_sizes) if self.frame_sizes else 0
            elapsed = time.time() - self.start_time
            fps = self.total_frames / elapsed if elapsed > 0 else 0
            mbit = (avg_size * 8 * fps) / 1e6 if avg_size else 0
            drop_rate = (self.dropped_frames / max(self.total_frames + self.dropped_frames, 1)) * 100
        return (f"FPS: {fps:.1f} | Encode: {avg_encode:.1f}ms | Send: {avg_send:.1f}ms | "
                f"FrameSize: {avg_size:.0f}B ({mbit:.1f}Mbps) | Dropped: {self.dropped_frames} "
                f"({drop_rate:.1f}%) | Total: {self.total_frames} frames in {elapsed:.0f}s")


stats = BenchmarkStats()


# ---------------------------------------------------------------------------
# Capture thread
# ---------------------------------------------------------------------------
class LatestQueue:
    """maxsize=1 queue that drops stale items so the newest always wins."""

    def __init__(self):
        self.q = None
        self.lock = threading.Lock()
        self.not_empty = threading.Event()

    def put(self, item):
        with self.lock:
            self.q = item
            self.not_empty.set()

    def get_latest(self, block=True, timeout=None):
        with self.lock:
            item = self.q
            self.q = None
            if item is not None:
                self.not_empty.clear()
                return item
            if not block:
                return None
        self.not_empty.wait(timeout)
        with self.lock:
            item = self.q
            self.q = None
            self.not_empty.clear()
            return item


def capture_thread_func(sct, monitor, width, height, raw_queue, stop_event, frame_interval):
    last_frame_time = 0.0
    while not stop_event.is_set():
        now = time.time()
        if frame_interval > 0:
            sleep_for = frame_interval - (now - last_frame_time)
            if sleep_for > 0:
                if stop_event.wait(sleep_for):
                    break
        last_frame_time = time.time()

        screenshot = sct.grab(monitor)
        img = Image.frombytes("RGB", screenshot.size, screenshot.bgra, "raw", "BGRX")
        if img.size != (width, height):
            img = img.resize((width, height), Image.Resampling.BILINEAR)
        raw_queue.put(img)  # drops a stale frame if encoder is busy


# ---------------------------------------------------------------------------
# Encoder thread (TurboJPEG when available, Pillow fallback)
# ---------------------------------------------------------------------------
def encoder_thread_func(raw_queue, jpeg_queue, quality, subsampling, use_turbojpeg,
                        turbo_jpeg, pixel_format, stop_event):
    while not stop_event.is_set():
        img = raw_queue.get_latest(timeout=0.5)
        if img is None:
            continue
        try:
            t0 = time.perf_counter()
            if use_turbojpeg and turbo_jpeg is not None and np is not None:
                arr = np.asarray(img)  # PIL RGB -> (H,W,3) uint8
                jpeg_data = turbo_jpeg.encode(arr, quality=quality,
                                              jpeg_subsampling=subsampling,
                                              pixel_format=pixel_format)
            else:
                buf = BytesIO()
                img.save(buf, format="JPEG", quality=quality)
                jpeg_data = buf.getvalue()
            stats.log_encode(time.perf_counter() - t0)
            jpeg_queue.put(jpeg_data)
        except Exception as e:
            print(f"Encode error: {e}")
            stats.log_drop()


# ---------------------------------------------------------------------------
def parse_args():
    parser = argparse.ArgumentParser(description="M5Stack Tab5 PC Monitor Host v2")
    parser.add_argument("--transport", "-t", choices=["tcp", "serial"],
                        default="tcp",
                        help="Transport: tcp=WiFi (default), serial=USB CDC")
    parser.add_argument("--ip", default=TCP_HOST_DEFAULT,
                        help=f"Tab5 IP (default {TCP_HOST_DEFAULT}, SoftAP gateway)")
    parser.add_argument("--port", "-p", help="Serial port (e.g. /dev/ttyACM0); forces serial")
    parser.add_argument("--quality", "-q", type=int, default=80,
                        help="JPEG quality 1-100 (default 80)")
    parser.add_argument("--fps", "-f", type=int, default=30,
                        help="Target max FPS (default 30; USB is ~15, WiFi ~25)")
    parser.add_argument("--baud", "-b", type=int, default=1500000,
                        help="Serial baud (default 1500000)")
    parser.add_argument("--subsampling", choices=["444", "422", "420"], default="444",
                        help="JPEG chroma subsampling (default 444; 444 keeps text sharp)")
    parser.add_argument("--width", type=int, default=1280, help="Output width (default 1280)")
    parser.add_argument("--height", type=int, default=720, help="Output height (default 720)")
    return parser.parse_args()


def main():
    args = parse_args()

    if args.port:
        args.transport = "serial"

    if args.transport == "serial" and not args.port:
        from serial.tools import list_ports
        for p in list_ports.comports():
            if "303A" in p.hwid or "USB" in p.description or "ACM" in p.device:
                args.port = p.device
                break
        if not args.port:
            print("Error: no serial port found; use --port")
            sys.exit(1)

    # --- transport -------------------------------------------------------
    if args.transport == "tcp":
        transport = TcpTransport(args.ip, TCP_PORT)
    else:
        transport = SerialTransport(args.port, args.baud)

    # --- encoder ---------------------------------------------------------
    use_turbojpeg = False
    turbo_jpeg = None
    pixel_format = None
    try:
        from turbojpeg import TurboJPEG, TJPF_RGB, TJSAMP_444, TJSAMP_422, TJSAMP_420
        turbo_jpeg = TurboJPEG()
        pixel_format = TJPF_RGB
        subsampling = {"444": TJSAMP_444, "422": TJSAMP_422, "420": TJSAMP_420}[args.subsampling]
        use_turbojpeg = True
        print(f"PyTurboJPEG: RGB -> JPEG q{args.quality} 4:{args.subsampling[0]}:0 (real HW encode)")
    except Exception:
        subsampling = args.subsampling
        print("PyTurboJPEG unavailable - using Pillow JPEG encoding.")

    width, height = args.width, args.height
    frame_interval = 1.0 / args.fps

    raw_queue = LatestQueue()
    jpeg_queue = LatestQueue()
    stop_event = threading.Event()

    sct = mss.mss()
    monitor = sct.monitors[1]
    print(f"Capturing monitor: {monitor}")

    capture_thread = threading.Thread(
        target=capture_thread_func,
        args=(sct, monitor, width, height, raw_queue, stop_event, frame_interval),
        daemon=True,
    )
    encoder_thread = threading.Thread(
        target=encoder_thread_func,
        args=(raw_queue, jpeg_queue, args.quality, subsampling, use_turbojpeg,
              turbo_jpeg, pixel_format, stop_event),
        daemon=True,
    )
    encoder_thread.start()
    capture_thread.start()

    print(f"Streaming {width}x{height} @ {args.fps}fps to {args.transport}...")
    print("Press Ctrl+C to stop.")

    seq_number = 0
    try:
        transport.connect()
    except OSError as e:
        print(f"Initial connect failed: {e}")
        transport.reconnect()

    try:
        while True:
            jpeg_data = jpeg_queue.get_latest(timeout=0.5)
            if jpeg_data is None:
                continue
            if len(jpeg_data) == 0:
                stats.log_drop()
                continue

            frame = build_frame(seq_number, jpeg_data)
            stats.log_frame_size(len(jpeg_data))

            t0 = time.perf_counter()
            if not transport.send(frame):
                stats.log_drop()
                transport.reconnect()
                continue
            stats.log_send(time.perf_counter() - t0)

            seq_number = (seq_number + 1) % (SEQ_MAX + 1)
            stats.log_frame()

            # log-drop counter for stale JPEGs discarded by LatestQueue
            if jpeg_queue.q is not None:
                stats.log_drop()

    except KeyboardInterrupt:
        print("\n--- Benchmark ---")
        print(stats.report())
        print("Stopping monitor host...")
    finally:
        stop_event.set()
        capture_thread.join(timeout=1.0)
        encoder_thread.join(timeout=1.0)
        transport.close()
        print("Closed.")


if __name__ == "__main__":
    main()
