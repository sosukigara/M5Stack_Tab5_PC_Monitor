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
  CRC16 = CRC-16/CCITT-FALSE over (VER + SEQ + SIZE + PAYLOAD)

Pipeline (3 stages, latest-wins)
--------------------------------
  capture thread -> raw_queue(1) -> encoder thread -> jpeg_queue(1) -> main(sender)
  Stale frames are discarded instead of accumulating — keeps latency bounded.
"""

import argparse
import binascii
import signal
import socket
import struct
import sys
import threading
import time
from collections import deque
from io import BytesIO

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

# Default max JPEG size (bytes) matching firmware receive buffer limits
DEFAULT_MAX_FRAME_KB_TCP = 240
DEFAULT_MAX_FRAME_KB_SERIAL = 480

# Pillow subsampling codes: 0 = 4:4:4, 1 = 4:2:2, 2 = 4:2:0
_PIL_SUBSAMPLING = {"444": 0, "422": 1, "420": 2}
_SUBSAMPLING_LABEL = {"444": "4:4:4", "422": "4:2:2", "420": "4:2:0"}


# ---------------------------------------------------------------------------
# CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection, no xorout)
# binascii.crc_hqx implements CRC-16/CCITT-FALSE in C (~25x faster than Python).
# ---------------------------------------------------------------------------
def crc16(data: bytes, init: int = 0xFFFF) -> int:
    return binascii.crc_hqx(data, init)


def build_frame(seq: int, payload: bytes) -> bytes:
    head = struct.pack(">BHI", VERSION, seq, len(payload))
    crc = binascii.crc_hqx(payload, binascii.crc_hqx(head, 0xFFFF))
    return MAGIC + head + struct.pack(">H", crc) + payload


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------
class TcpTransport:
    """Push frames to the Tab5 TCP server. Reconnects with exponential backoff."""

    def __init__(self, host, port, timeout=5.0, stop_event=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.stop_event = stop_event
        self.sock = None

    def connect(self):
        self.close()
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
        except OSError:
            pass
        sock.settimeout(self.timeout)
        self.sock = sock
        print(f"TCP connected: {self.host}:{self.port} (TCP_NODELAY on)")

    def send(self, data: bytes) -> bool:
        if self.sock is None:
            try:
                self.connect()
            except OSError:
                return False
        try:
            self.sock.sendall(data)
            return True
        except OSError:
            self.close()
            return False

    def reconnect(self) -> bool:
        delay = 0.5
        while True:
            if self.stop_event and self.stop_event.is_set():
                return False
            try:
                self.connect()
                return True
            except OSError as e:
                print(f"TCP connect failed ({e}); retrying in {delay:.1f}s...")
                if self.stop_event:
                    if self.stop_event.wait(delay):
                        return False
                else:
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
    """USB CDC transport with connect/reconnect support."""

    def __init__(self, port, baud, write_timeout=2.0, stop_event=None):
        self.port = port
        self.baud = baud
        self.write_timeout = write_timeout
        self.stop_event = stop_event
        self.ser = None

    def connect(self):
        import serial

        self.close()
        self.ser = serial.Serial(
            self.port,
            baudrate=self.baud,
            timeout=1.0,
            write_timeout=self.write_timeout,
        )
        print(f"Serial opened: {self.port} @ {self.baud} baud (write_timeout={self.write_timeout}s)")

    def send(self, data: bytes) -> bool:
        if self.ser is None or not self.ser.is_open:
            return False
        try:
            self.ser.write(data)
            return True
        except Exception as e:
            print(f"Serial write error: {e}")
            self.close()
            return False

    def reconnect(self) -> bool:
        delay = 1.0
        while True:
            if self.stop_event and self.stop_event.is_set():
                return False
            try:
                self.connect()
                return True
            except Exception as e:
                print(f"Serial reconnect failed ({e}); retrying in {delay:.1f}s...")
                if self.stop_event:
                    if self.stop_event.wait(delay):
                        return False
                else:
                    time.sleep(delay)
                delay = min(delay * 2, 10.0)

    def close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None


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
        self.start_time = time.monotonic()

    def log_encode(self, seconds):
        with self.lock:
            self.encode_times.append(seconds * 1000.0)

    def log_send(self, seconds):
        with self.lock:
            self.send_times.append(seconds * 1000.0)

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
            avg_encode = sum(self.encode_times) / len(self.encode_times) if self.encode_times else 0.0
            avg_send = sum(self.send_times) / len(self.send_times) if self.send_times else 0.0
            avg_size = sum(self.frame_sizes) / len(self.frame_sizes) if self.frame_sizes else 0.0
            elapsed = time.monotonic() - self.start_time
            fps = self.total_frames / elapsed if elapsed > 0 else 0.0
            mbit = (avg_size * 8.0 * fps) / 1e6 if avg_size else 0.0
            drop_rate = (self.dropped_frames / max(self.total_frames + self.dropped_frames, 1)) * 100.0
        return (
            f"FPS: {fps:.1f} | Encode: {avg_encode:.1f}ms | Send: {avg_send:.1f}ms | "
            f"FrameSize: {avg_size / 1024:.1f}KB ({mbit:.1f}Mbps) | Dropped: {self.dropped_frames} "
            f"({drop_rate:.1f}%) | Total: {self.total_frames} frames in {elapsed:.0f}s"
        )


stats = BenchmarkStats()


# ---------------------------------------------------------------------------
# Latest-wins single-slot queue
# ---------------------------------------------------------------------------
class LatestQueue:
    """Single-slot queue that overwrites stale items so the newest always wins."""

    def __init__(self):
        self._item = None
        self._lock = threading.Lock()
        self._not_empty = threading.Event()

    def put(self, item) -> bool:
        """Store item, returning True if an unconsumed older item was overwritten."""
        with self._lock:
            overwritten = self._item is not None
            self._item = item
            self._not_empty.set()
            return overwritten

    def get_latest(self, block=True, timeout=None):
        with self._lock:
            item = self._item
            self._item = None
            if item is not None:
                self._not_empty.clear()
                return item
            if not block:
                return None
        if not self._not_empty.wait(timeout):
            return None
        with self._lock:
            item = self._item
            self._item = None
            self._not_empty.clear()
            return item


# ---------------------------------------------------------------------------
# Capture thread (mss created inside thread for X11/GDI thread-safety)
# ---------------------------------------------------------------------------
def capture_thread_func(monitor_idx, width, height, raw_queue, stop_event,
                        frame_interval, direct_bgrx):
    with mss.mss() as sct:
        monitors = sct.monitors
        if monitor_idx < 0 or monitor_idx >= len(monitors):
            print(f"Warning: monitor {monitor_idx} not found (available 0..{len(monitors) - 1}); using 1.")
            monitor_idx = 1 if len(monitors) > 1 else 0
        monitor = monitors[monitor_idx]
        print(f"Capturing monitor {monitor_idx}: {monitor}")

        next_frame_time = time.monotonic()
        while not stop_event.is_set():
            if frame_interval > 0:
                now = time.monotonic()
                sleep_for = next_frame_time - now
                if sleep_for > 0:
                    if stop_event.wait(sleep_for):
                        break
                    next_frame_time += frame_interval
                else:
                    next_frame_time = now + frame_interval

            screenshot = sct.grab(monitor)
            sw, sh = screenshot.size

            if direct_bgrx and sw == width and sh == height:
                # Zero-copy BGRX path directly into TurboJPEG (skips PIL RGB conversion)
                frame_item = ("bgrx", bytes(screenshot.bgra), width, height)
            else:
                img = Image.frombytes("RGB", (sw, sh), screenshot.bgra, "raw", "BGRX")
                if (sw, sh) != (width, height):
                    img = img.resize((width, height), Image.Resampling.BILINEAR)
                frame_item = ("pil", img, width, height)

            if raw_queue.put(frame_item):
                stats.log_drop()


# ---------------------------------------------------------------------------
# Encoder thread (TurboJPEG when available, Pillow fallback)
# ---------------------------------------------------------------------------
def _encode_once(frame_item, quality, subsampling_str, use_turbojpeg,
                 turbo_jpeg, tj_subsampling, tj_pf_rgb, tj_pf_bgrx) -> bytes:
    kind, data, w, h = frame_item
    if use_turbojpeg and turbo_jpeg is not None and np is not None:
        if kind == "bgrx":
            arr = np.frombuffer(data, dtype=np.uint8).reshape((h, w, 4))
            return turbo_jpeg.encode(
                arr,
                quality=quality,
                jpeg_subsampling=tj_subsampling,
                pixel_format=tj_pf_bgrx,
            )
        arr = np.asarray(data)  # PIL RGB -> (H, W, 3) uint8
        return turbo_jpeg.encode(
            arr,
            quality=quality,
            jpeg_subsampling=tj_subsampling,
            pixel_format=tj_pf_rgb,
        )

    buf = BytesIO()
    data.save(buf, format="JPEG", quality=quality, subsampling=_PIL_SUBSAMPLING[subsampling_str])
    return buf.getvalue()


def encoder_thread_func(raw_queue, jpeg_queue, quality, subsampling_str,
                        max_frame_bytes, use_turbojpeg, turbo_jpeg,
                        tj_subsampling, tj_pf_rgb, tj_pf_bgrx, stop_event):
    while not stop_event.is_set():
        frame_item = raw_queue.get_latest(timeout=0.5)
        if frame_item is None:
            continue
        try:
            t0 = time.perf_counter()
            q = quality
            jpeg_data = _encode_once(
                frame_item, q, subsampling_str, use_turbojpeg,
                turbo_jpeg, tj_subsampling, tj_pf_rgb, tj_pf_bgrx,
            )
            # Adaptive quality cap so a complex frame never exceeds firmware buffer
            while max_frame_bytes > 0 and len(jpeg_data) > max_frame_bytes and q > 20:
                q = max(20, q - 15)
                jpeg_data = _encode_once(
                    frame_item, q, subsampling_str, use_turbojpeg,
                    turbo_jpeg, tj_subsampling, tj_pf_rgb, tj_pf_bgrx,
                )
            stats.log_encode(time.perf_counter() - t0)
            if jpeg_queue.put(jpeg_data):
                stats.log_drop()
        except Exception as e:
            print(f"Encode error: {e}")
            stats.log_drop()


# ---------------------------------------------------------------------------
def parse_args():
    parser = argparse.ArgumentParser(description="M5Stack Tab5 PC Monitor Host v2")
    parser.add_argument(
        "--transport", "-t", choices=["tcp", "serial"], default="tcp",
        help="Transport: tcp=WiFi (default), serial=USB CDC",
    )
    parser.add_argument(
        "--ip", default=TCP_HOST_DEFAULT,
        help=f"Tab5 IP (default {TCP_HOST_DEFAULT}, SoftAP gateway)",
    )
    parser.add_argument(
        "--port", "-p",
        help="Serial port (e.g. /dev/ttyACM0); forces serial transport",
    )
    parser.add_argument(
        "--quality", "-q", type=int, default=80,
        help="JPEG quality 1-100 (default 80)",
    )
    parser.add_argument(
        "--fps", "-f", type=int, default=30,
        help="Target max FPS (default 30; 0 = uncapped)",
    )
    parser.add_argument(
        "--baud", "-b", type=int, default=1500000,
        help="Serial baud rate (default 1500000)",
    )
    parser.add_argument(
        "--subsampling", choices=["444", "422", "420"], default="444",
        help="JPEG chroma subsampling (default 444; use 420 for highest FPS)",
    )
    parser.add_argument(
        "--width", type=int, default=1280,
        help="Output width (default 1280)",
    )
    parser.add_argument(
        "--height", type=int, default=720,
        help="Output height (default 720)",
    )
    parser.add_argument(
        "--monitor", "-m", type=int, default=1,
        help="Monitor index to capture (default 1 = primary; 0 = all monitors)",
    )
    parser.add_argument(
        "--max-frame-kb", type=int, default=None,
        help="Max JPEG payload size in KB before stepping down quality "
             f"(default {DEFAULT_MAX_FRAME_KB_TCP} for tcp, {DEFAULT_MAX_FRAME_KB_SERIAL} for serial; 0 = disable)",
    )
    parser.add_argument(
        "--stats-interval", type=float, default=5.0,
        help="Print live performance stats every N seconds (default 5.0; 0 = disable)",
    )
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

    stop_event = threading.Event()

    def _handle_signal(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)

    # --- transport -------------------------------------------------------
    if args.transport == "tcp":
        transport = TcpTransport(args.ip, TCP_PORT, stop_event=stop_event)
        max_frame_kb = DEFAULT_MAX_FRAME_KB_TCP if args.max_frame_kb is None else args.max_frame_kb
    else:
        transport = SerialTransport(args.port, args.baud, stop_event=stop_event)
        max_frame_kb = DEFAULT_MAX_FRAME_KB_SERIAL if args.max_frame_kb is None else args.max_frame_kb
    max_frame_bytes = max(0, max_frame_kb) * 1024

    # --- encoder ---------------------------------------------------------
    use_turbojpeg = False
    turbo_jpeg = None
    tj_subsampling = None
    tj_pf_rgb = None
    tj_pf_bgrx = None
    try:
        from turbojpeg import TurboJPEG, TJPF_BGRX, TJPF_RGB, TJSAMP_420, TJSAMP_422, TJSAMP_444

        turbo_jpeg = TurboJPEG()
        tj_pf_rgb = TJPF_RGB
        tj_pf_bgrx = TJPF_BGRX
        tj_subsampling = {"444": TJSAMP_444, "422": TJSAMP_422, "420": TJSAMP_420}[args.subsampling]
        use_turbojpeg = np is not None
        if use_turbojpeg:
            print(f"PyTurboJPEG enabled: q{args.quality} {_SUBSAMPLING_LABEL[args.subsampling]}")
        else:
            print("NumPy unavailable - falling back to Pillow JPEG encoding.")
    except Exception:
        print(f"PyTurboJPEG unavailable - using Pillow JPEG (q{args.quality} {_SUBSAMPLING_LABEL[args.subsampling]}).")

    width, height = args.width, args.height
    frame_interval = (1.0 / args.fps) if args.fps > 0 else 0.0

    raw_queue = LatestQueue()
    jpeg_queue = LatestQueue()

    capture_thread = threading.Thread(
        target=capture_thread_func,
        args=(args.monitor, width, height, raw_queue, stop_event, frame_interval, use_turbojpeg),
        daemon=True,
    )
    encoder_thread = threading.Thread(
        target=encoder_thread_func,
        args=(
            raw_queue, jpeg_queue, args.quality, args.subsampling, max_frame_bytes,
            use_turbojpeg, turbo_jpeg, tj_subsampling, tj_pf_rgb, tj_pf_bgrx, stop_event,
        ),
        daemon=True,
    )
    encoder_thread.start()
    capture_thread.start()

    fps_label = f"{args.fps}fps" if args.fps > 0 else "uncapped"
    print(f"Streaming {width}x{height} @ {fps_label} via {args.transport} (max frame {max_frame_kb}KB)...")
    print("Press Ctrl+C to stop.")

    seq_number = 0
    last_stats_time = time.monotonic()

    try:
        try:
            transport.connect()
        except Exception as e:
            print(f"Initial connect failed: {e}")
            if not transport.reconnect():
                return

        while not stop_event.is_set():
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
                if not transport.reconnect():
                    break
                continue
            stats.log_send(time.perf_counter() - t0)

            seq_number = (seq_number + 1) & SEQ_MAX
            stats.log_frame()

            if args.stats_interval > 0:
                now = time.monotonic()
                if now - last_stats_time >= args.stats_interval:
                    print(stats.report())
                    last_stats_time = now

    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        print("\n--- Benchmark ---")
        print(stats.report())
        print("Stopping monitor host...")
        capture_thread.join(timeout=1.0)
        encoder_thread.join(timeout=1.0)
        transport.close()
        print("Closed.")


if __name__ == "__main__":
    main()
