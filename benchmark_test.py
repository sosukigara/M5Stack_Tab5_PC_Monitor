#!/usr/bin/env python3
"""M5Stack Tab5 PC Monitor - throughput benchmark (protocol v2).

Streams JPEG frames to the Tab5 for a fixed duration over either TCP
(WiFi soft-AP, default) or USB serial, and reports measured FPS/bandwidth.

Usage:
    python benchmark_test.py                          # TCP, default AP IP
    python benchmark_test.py --transport serial --port /dev/ttyACM0
    python benchmark_test.py --ip 192.168.4.1 --quality 85 --fps 30
"""
import argparse
import binascii
import socket
import struct
import sys
import time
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
TCP_HOST_DEFAULT = "192.168.4.1"

_PIL_SUBSAMPLING = {"444": 0, "422": 1, "420": 2}


def crc16(data: bytes, init: int = 0xFFFF) -> int:
    return binascii.crc_hqx(data, init)


def build_frame(seq: int, payload: bytes) -> bytes:
    head = struct.pack(">BHI", VERSION, seq, len(payload))
    crc = binascii.crc_hqx(payload, binascii.crc_hqx(head, 0xFFFF))
    return MAGIC + head + struct.pack(">H", crc) + payload


class TcpTransport:
    def __init__(self, host, port, timeout=5.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = None

    def connect(self):
        self.close()
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
        except OSError:
            pass
        sock.settimeout(self.timeout)
        self.sock = sock

    def send(self, data: bytes) -> bool:
        if self.sock is None:
            self.connect()
        try:
            self.sock.sendall(data)
            return True
        except OSError:
            self.close()
            return False

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


class SerialTransport:
    def __init__(self, port, baud):
        self.port = port
        self.baud = baud
        self.ser = None

    def connect(self):
        import serial

        self.close()
        self.ser = serial.Serial(self.port, baudrate=self.baud, timeout=5.0, write_timeout=2.0)
        self.ser.dtr = True
        self.ser.rts = True
        time.sleep(1.5)
        self.ser.reset_input_buffer()
        self.ser.reset_output_buffer()

    def send(self, data: bytes) -> bool:
        if self.ser is None or not self.ser.is_open:
            return False
        try:
            self.ser.write(data)
            return True
        except Exception:
            return False

    def close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None


def main():
    parser = argparse.ArgumentParser(description="Tab5 throughput benchmark (protocol v2)")
    parser.add_argument("--transport", "-t", choices=["tcp", "serial"], default="tcp",
                        help="Transport: tcp=WiFi (default), serial=USB CDC")
    parser.add_argument("--ip", default=TCP_HOST_DEFAULT,
                        help=f"Tab5 IP (default {TCP_HOST_DEFAULT}, SoftAP gateway)")
    parser.add_argument("--port", "-p", help="Serial port (e.g. /dev/ttyACM0); forces serial")
    parser.add_argument("--quality", "-q", type=int, default=80, help="JPEG quality 1-100 (default 80)")
    parser.add_argument("--fps", "-f", type=int, default=0,
                        help="Target max FPS (default 0 = as fast as possible)")
    parser.add_argument("--baud", "-b", type=int, default=1500000, help="Serial baud (default 1500000)")
    parser.add_argument("--subsampling", choices=["444", "422", "420"], default="444",
                        help="JPEG chroma subsampling (default 444)")
    parser.add_argument("--duration", type=float, default=10.0, help="Benchmark duration in seconds (default 10)")
    parser.add_argument("--width", type=int, default=1280, help="Output width (default 1280)")
    parser.add_argument("--height", type=int, default=720, help="Output height (default 720)")
    parser.add_argument("--monitor", "-m", type=int, default=1, help="Monitor index (default 1)")
    args = parser.parse_args()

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

    if args.transport == "tcp":
        transport = TcpTransport(args.ip, TCP_PORT)
        print(f"Benchmarking TCP {args.ip}:{TCP_PORT} for {args.duration}s...")
    else:
        transport = SerialTransport(args.port, args.baud)
        print(f"Benchmarking serial {args.port} @ {args.baud} baud for {args.duration}s...")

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
            print(f"PyTurboJPEG enabled (q{args.quality}, {args.subsampling})")
        else:
            print("NumPy unavailable - using Pillow JPEG")
    except Exception:
        print(f"Pillow JPEG (PyTurboJPEG unavailable, q{args.quality}, {args.subsampling})")

    width, height = args.width, args.height
    frame_count = 0
    total_bytes = 0
    total_encode = 0.0
    total_send = 0.0
    seq_number = 0
    frame_interval = (1.0 / args.fps) if args.fps > 0 else 0.0

    transport.connect()
    start = time.monotonic()
    last_log = start

    with mss.mss() as sct:
        monitor_idx = args.monitor if 0 <= args.monitor < len(sct.monitors) else 1
        monitor = sct.monitors[monitor_idx]
        try:
            while time.monotonic() - start < args.duration:
                if frame_interval:
                    next_slot = start + (frame_count + 1) * frame_interval
                    wait = next_slot - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)

                screenshot = sct.grab(monitor)
                sw, sh = screenshot.size

                t0 = time.perf_counter()
                if use_turbojpeg and sw == width and sh == height:
                    arr = np.frombuffer(screenshot.bgra, dtype=np.uint8).reshape((height, width, 4))
                    jpeg_data = turbo_jpeg.encode(
                        arr, quality=args.quality,
                        jpeg_subsampling=tj_subsampling, pixel_format=tj_pf_bgrx,
                    )
                else:
                    img = Image.frombytes("RGB", (sw, sh), screenshot.bgra, "raw", "BGRX")
                    if (sw, sh) != (width, height):
                        img = img.resize((width, height), Image.Resampling.BILINEAR)
                    if use_turbojpeg:
                        jpeg_data = turbo_jpeg.encode(
                            np.asarray(img), quality=args.quality,
                            jpeg_subsampling=tj_subsampling, pixel_format=tj_pf_rgb,
                        )
                    else:
                        buf = BytesIO()
                        img.save(buf, format="JPEG", quality=args.quality,
                                 subsampling=_PIL_SUBSAMPLING[args.subsampling])
                        jpeg_data = buf.getvalue()
                encode_ms = (time.perf_counter() - t0) * 1000.0

                frame = build_frame(seq_number, jpeg_data)
                t0 = time.perf_counter()
                if not transport.send(frame):
                    print("\nSend failed - reconnecting...")
                    transport.connect()
                    continue
                send_ms = (time.perf_counter() - t0) * 1000.0

                frame_count += 1
                total_bytes += len(jpeg_data)
                total_encode += encode_ms
                total_send += send_ms
                seq_number = (seq_number + 1) & SEQ_MAX

                now = time.monotonic()
                if now - last_log >= 1.0:
                    elapsed_now = now - start
                    fps = frame_count / elapsed_now
                    kb_s = total_bytes / elapsed_now / 1024.0
                    avg_encode = total_encode / frame_count
                    avg_send = total_send / frame_count
                    print(
                        f"\r{fps:.1f} FPS, {kb_s:.0f} KB/s, "
                        f"enc:{avg_encode:.1f}ms snd:{avg_send:.1f}ms {len(jpeg_data) / 1024:.1f}KB/fr",
                        end="",
                        flush=True,
                    )
                    last_log = now

        except KeyboardInterrupt:
            pass
        finally:
            elapsed = time.monotonic() - start
            avg_fps = frame_count / elapsed if elapsed > 0 else 0.0
            avg_kb = total_bytes / elapsed / 1024.0 if elapsed > 0 else 0.0
            avg_encode = total_encode / frame_count if frame_count else 0.0
            avg_send = total_send / frame_count if frame_count else 0.0
            print(f"\n{'=' * 40}")
            print(f"Total: {frame_count} frames in {elapsed:.1f}s")
            print(f"Average: {avg_fps:.2f} FPS, {avg_kb:.0f} KB/s")
            print(f"Encode: {avg_encode:.1f}ms avg | Send: {avg_send:.1f}ms avg")
            print(f"Per frame: {total_bytes / frame_count / 1024:.1f} KB avg" if frame_count else "No frames")
            transport.close()


if __name__ == "__main__":
    main()
