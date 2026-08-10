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
import socket
import struct
import sys
import time
from io import BytesIO

from PIL import Image
import mss

MAGIC = bytes([0xAA, 0xBB, 0xCC, 0xDD])
VERSION = 0x02
SEQ_MAX = 0xFFFF
TCP_PORT = 5000
TCP_HOST_DEFAULT = "192.168.4.1"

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


class TcpTransport:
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

    def send(self, data: bytes) -> bool:
        if self.sock is None:
            self.connect()
        try:
            self.sock.sendall(data)
            return True
        except OSError:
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
        import serial
        self.ser = serial.Serial(port, baudrate=baud, timeout=5.0)
        self.ser.dtr = True
        self.ser.rts = True
        time.sleep(1.5)
        self.ser.reset_input_buffer()
        self.ser.reset_output_buffer()

    def send(self, data: bytes) -> bool:
        try:
            self.ser.write(data)
            self.ser.flush()
            return True
        except OSError:
            return False

    def close(self):
        self.ser.close()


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
    parser.add_argument("--duration", type=float, default=10.0, help="Benchmark duration in seconds (default 10)")
    parser.add_argument("--width", type=int, default=1280, help="Output width (default 1280)")
    parser.add_argument("--height", type=int, default=720, help="Output height (default 720)")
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
    try:
        from turbojpeg import TurboJPEG, TJPF_RGB, TJSAMP_444
        turbo_jpeg = TurboJPEG()
        use_turbojpeg = True
        print("PyTurboJPEG enabled")
    except Exception:
        print("Pillow JPEG (PyTurboJPEG unavailable)")

    WIDTH, HEIGHT = args.width, args.height
    frame_count = 0
    total_bytes = 0
    total_encode = 0.0
    total_send = 0.0
    seq_number = 0
    start = time.time()
    last_log = start
    frame_interval = (1.0 / args.fps) if args.fps > 0 else 0.0

    try:
        transport.connect()
    except AttributeError:
        pass

    with mss.mss() as sct:
        monitor = sct.monitors[1]
        try:
            while time.time() - start < args.duration:
                if frame_interval:
                    next_slot = start + (frame_count + 1) * frame_interval
                    wait = next_slot - time.time()
                    if wait > 0:
                        time.sleep(wait)

                screenshot = sct.grab(monitor)
                img = Image.frombytes("RGB", screenshot.size, screenshot.bgra, "raw", "BGRX")
                if img.size != (WIDTH, HEIGHT):
                    img = img.resize((WIDTH, HEIGHT), Image.Resampling.BILINEAR)

                t0 = time.perf_counter()
                buf = BytesIO()
                if use_turbojpeg:
                    img.save(buf, format="JPEG", quality=args.quality)
                else:
                    img.save(buf, format="JPEG", quality=args.quality)
                jpeg_data = buf.getvalue()
                encode_ms = (time.perf_counter() - t0) * 1000

                frame = build_frame(seq_number, jpeg_data)
                t0 = time.perf_counter()
                if not transport.send(frame):
                    print("\nSend failed - reconnecting...")
                    transport.connect()
                send_ms = (time.perf_counter() - t0) * 1000

                frame_count += 1
                total_bytes += len(jpeg_data)
                total_encode += encode_ms
                total_send += send_ms
                seq_number = (seq_number + 1) % (SEQ_MAX + 1)

                now = time.time()
                if now - last_log >= 1.0:
                    fps = frame_count / (now - start)
                    kb_s = total_bytes / (now - start) / 1024
                    avg_encode = total_encode / frame_count
                    avg_send = total_send / frame_count
                    print(f"\r{fps:.1f} FPS, {kb_s:.0f} KB/s, "
                          f"enc:{avg_encode:.1f}ms snd:{avg_send:.1f}ms {len(jpeg_data)}B/fr", end="")
                    last_log = now

        except KeyboardInterrupt:
            pass
        finally:
            elapsed = time.time() - start
            avg_fps = frame_count / elapsed if elapsed > 0 else 0
            avg_kb = total_bytes / elapsed / 1024 if elapsed > 0 else 0
            avg_encode = total_encode / frame_count if frame_count > 0 else 0
            avg_send = total_send / frame_count if frame_count > 0 else 0
            print(f"\n{'='*40}")
            print(f"Total: {frame_count} frames in {elapsed:.1f}s")
            print(f"Average: {avg_fps:.2f} FPS, {avg_kb:.0f} KB/s")
            print(f"Encode: {avg_encode:.1f}ms avg | Send: {avg_send:.1f}ms avg")
            print(f"Per frame: {total_bytes/frame_count/1024:.1f} KB avg" if frame_count else "No frames")
            transport.close()


if __name__ == "__main__":
    main()
