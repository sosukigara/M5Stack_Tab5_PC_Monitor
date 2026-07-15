#!/usr/bin/env python3
import sys, time, struct
from io import BytesIO
import serial
from PIL import Image
import mss

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM4"
BAUD = int(sys.argv[2]) if len(sys.argv) > 2 else 1500000

ser = serial.Serial(PORT, baudrate=BAUD, timeout=5.0)
ser.dtr = True
ser.rts = True
time.sleep(1.5)
ser.reset_input_buffer()
ser.reset_output_buffer()

WIDTH, HEIGHT = 1280, 720
HEADER = bytes([0xAA, 0xBB, 0xCC, 0xDD])

# Try PyTurboJPEG
use_turbojpeg = False
try:
    from turbojpeg import TurboJPEG
    TurboJPEG()
    use_turbojpeg = True
    print("PyTurboJPEG enabled")
except Exception:
    print("Pillow JPEG (PyTurboJPEG unavailable)")

frame_count = 0
total_bytes = 0
total_encode = 0.0
total_send = 0.0
start = time.time()
last_log = start
seq_number = 0
SEQ_MAX = 65535

print(f"Streaming for 10 seconds on {PORT} @ {BAUD} baud...")

with mss.mss() as sct:
    monitor = sct.monitors[1]
    try:
        while time.time() - start < 10:
            screenshot = sct.grab(monitor)
            img = Image.frombytes("RGB", screenshot.size, screenshot.bgra, "raw", "BGRX")
            if img.size != (WIDTH, HEIGHT):
                img = img.resize((WIDTH, HEIGHT), Image.Resampling.BILINEAR)

            t0 = time.perf_counter()
            if use_turbojpeg:
                # Fallback to PIL for resize, use PIL JPEG for benchmark simplicity
                buf = BytesIO()
                img.save(buf, format="JPEG", quality=80)
                jpeg_data = buf.getvalue()
            else:
                buf = BytesIO()
                img.save(buf, format="JPEG", quality=80)
                jpeg_data = buf.getvalue()
            encode_ms = (time.perf_counter() - t0) * 1000

            seq_bytes = struct.pack(">H", seq_number)
            size_bytes = struct.pack(">I", len(jpeg_data))

            t0 = time.perf_counter()
            ser.write(HEADER + seq_bytes + size_bytes + jpeg_data)
            ser.flush()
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
        ser.close()
