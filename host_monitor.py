#!/usr/bin/env python3
import sys
import time
import struct
import argparse
import threading
from io import BytesIO
from collections import deque
import serial
from serial.tools import list_ports
from PIL import Image
import mss

def parse_args():
    parser = argparse.ArgumentParser(description="M5Stack Tab5 Linux Mirror Monitor Host")
    parser.add_argument("--port", "-p", help="Serial port (e.g. /dev/ttyACM0 or COM4). Auto-detected if not specified.")
    parser.add_argument("--quality", "-q", type=int, default=80, help="JPEG compression quality (1-100, default 80)")
    parser.add_argument("--fps", "-f", type=int, default=60, help="Target maximum FPS (default 60)")
    parser.add_argument("--baud", "-b", type=int, default=1500000, help="Serial baud rate (default 1500000)")
    return parser.parse_args()

def auto_detect_port():
    ports = list_ports.comports()
    # Prefer Espressif TinyUSB CDC (Native USB), fallback to USB-Serial-JTAG
    for p in ports:
        if "303A" in p.hwid and "1002" in p.hwid:
            return p.device
    for p in ports:
        if "303A" in p.hwid and "1001" in p.hwid:
            return p.device
    for p in ports:
        if "USB" in p.description or "ACM" in p.device:
            return p.device
    return None

# --- Benchmark stats ---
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
            drop_rate = (self.dropped_frames / max(self.total_frames + self.dropped_frames, 1)) * 100
        return (f"FPS: {fps:.1f} | Encode: {avg_encode:.1f}ms | Send: {avg_send:.1f}ms | "
                f"FrameSize: {avg_size:.0f}B | Dropped: {self.dropped_frames} ({drop_rate:.1f}%) | "
                f"Total: {self.total_frames} frames in {elapsed:.0f}s")

stats = BenchmarkStats()


def encoder_thread_func(img_queue, result_queue, quality, width, height):
    while True:
        item = img_queue.get()
        if item is None:
            break
        seq, img = item
        try:
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            jpeg_data = buf.getvalue()
            result_queue.put((seq, jpeg_data))
        except Exception as e:
            print(f"Encode error: {e}")
            result_queue.put((seq, None))


def main():
    args = parse_args()
    
    port = args.port
    if not port:
        port = auto_detect_port()
        if not port:
            print("Error: No serial port specified and auto-detection failed.")
            sys.exit(1)
            
    print(f"Connecting to M5Stack on port: {port}...")
    try:
        ser = serial.Serial(port, baudrate=args.baud, timeout=1.0)
    except Exception as e:
        print(f"Error opening serial port: {e}")
        sys.exit(1)
        
    print("Serial port opened successfully.")
    print("Waiting 1.5 seconds for M5Stack to boot up...")
    time.sleep(1.5)
    ser.reset_input_buffer()
    ser.reset_output_buffer()
    
    # Target resolution for M5Stack Tab5-P4
    WIDTH, HEIGHT = 1280, 720
    
    # Sync header
    HEADER = bytes([0xAA, 0xBB, 0xCC, 0xDD])
    
    frame_interval = 1.0 / args.fps
    
    # Sequence number management
    seq_number = 0
    SEQ_MAX = 65535
    
    # Try PyTurboJPEG
    use_turbojpeg = False
    turbo_jpeg = None
    try:
        from turbojpeg import TurboJPEG
        turbo_jpeg = TurboJPEG()
        use_turbojpeg = True
        print("PyTurboJPEG available - using hardware-accelerated JPEG encoding.")
    except Exception:
        print("PyTurboJPEG not available - falling back to Pillow JPEG encoding.")
    
    # Pipelining: encoder thread
    img_queue = None
    result_queue = None
    encoder_thread = None
    if use_turbojpeg:
        import queue
        img_queue = queue.Queue(maxsize=2)
        result_queue = queue.Queue(maxsize=2)
        encoder_thread = threading.Thread(
            target=encoder_thread_func,
            args=(img_queue, result_queue, args.quality, WIDTH, HEIGHT),
            daemon=True
        )
        encoder_thread.start()
    
    with mss.mss() as sct:
        # Get primary monitor info
        monitor = sct.monitors[1]
        print(f"Capturing monitor: {monitor}")
        
        last_frame_time = time.time()
        pending_encode = False
        pending_seq = 0
        
        try:
            while True:
                now = time.time()
                elapsed = now - last_frame_time
                if elapsed < frame_interval:
                    time.sleep(frame_interval - elapsed)
                last_frame_time = time.time()
                
                if pending_encode and result_queue and not result_queue.empty():
                    stats.log_drop()
                    continue
                
                # 1. Capture screen
                t0 = time.perf_counter()
                screenshot = sct.grab(monitor)
                t_capture = time.perf_counter() - t0
                
                # 2. Convert to PIL Image
                img = Image.frombytes("RGB", screenshot.size, screenshot.bgra, "raw", "BGRX")
                
                # 3. Resize to Tab5 resolution
                if img.size != (WIDTH, HEIGHT):
                    img = img.resize((WIDTH, HEIGHT), Image.Resampling.BILINEAR)
                
                # 4. Encode to JPEG
                t0 = time.perf_counter()
                if use_turbojpeg and img_queue is not None:
                    img_queue.put((seq_number, img))
                    pending_encode = True
                    pending_seq = seq_number
                    if result_queue is not None:
                        try:
                            r_seq, jpeg_data = result_queue.get(timeout=2.0)
                            pending_encode = False
                            if jpeg_data is None:
                                stats.log_drop()
                                seq_number = (seq_number + 1) % (SEQ_MAX + 1)
                                continue
                            stats.log_encode(time.perf_counter() - t0)
                        except Exception:
                            stats.log_drop()
                            seq_number = (seq_number + 1) % (SEQ_MAX + 1)
                            continue
                else:
                    buf = BytesIO()
                    img.save(buf, format="JPEG", quality=args.quality)
                    jpeg_data = buf.getvalue()
                    stats.log_encode(time.perf_counter() - t0)
                
                stats.log_frame_size(len(jpeg_data))
                
                # 5. Build and send packet: HEADER + SEQ(2B) + SIZE(4B) + JPEG
                seq_bytes = struct.pack(">H", seq_number)
                size_bytes = struct.pack(">I", len(jpeg_data))
                
                t0 = time.perf_counter()
                try:
                    ser.write(HEADER + seq_bytes + size_bytes + jpeg_data)
                    ser.flush()
                except serial.SerialException as e:
                    print(f"Serial write error: {e}")
                    stats.log_drop()
                    seq_number = (seq_number + 1) % (SEQ_MAX + 1)
                    continue
                stats.log_send(time.perf_counter() - t0)
                
                seq_number = (seq_number + 1) % (SEQ_MAX + 1)
                stats.log_frame()
                    
        except KeyboardInterrupt:
            print("\n--- Benchmark ---")
            print(stats.report())
            print("Stopping monitor host...")
        finally:
            if img_queue is not None:
                img_queue.put(None)
            if encoder_thread and encoder_thread.is_alive():
                encoder_thread.join(timeout=1.0)
            ser.close()
            print("Serial port closed.")

if __name__ == "__main__":
    main()
