#include <Arduino.h>
#include <M5Unified.h>

static const uint32_t BUFFER_SIZE = 512 * 1024;
static const uint32_t RX_BUFFER_SIZE = 256 * 1024;
static const uint16_t SEQ_MASK = 0xFFFF;

uint8_t* buffers[2];
int activeBuffer = 0;

volatile uint16_t lastSeq = 0;
volatile bool firstFrame = true;
volatile uint32_t frameCount = 0;
volatile uint32_t dropCount = 0;

void setup() {
  auto cfg = M5.config();
  M5.begin(cfg);

  M5.Display.setRotation(0);
  M5.Display.clear(TFT_BLACK);

  // Double buffering: allocate two buffers
  if (psramInit()) {
    buffers[0] = (uint8_t*)ps_malloc(BUFFER_SIZE);
    buffers[1] = (uint8_t*)ps_malloc(BUFFER_SIZE);
  }
  for (int i = 0; i < 2; i++) {
    if (!buffers[i]) {
      buffers[i] = (uint8_t*)malloc(BUFFER_SIZE);
    }
  }

  Serial.end();
  delay(100);

  Serial.setRxBufferSize(RX_BUFFER_SIZE);
  Serial.begin(1500000);
  Serial.setTimeout(2000);

  M5.Display.setTextSize(2);
  M5.Display.setTextColor(TFT_GREEN);
  M5.Display.setCursor(10, 10);
  M5.Display.println("M5Stack PC Monitor Ready");
  M5.Display.printf("Width: %d, Height: %d\n", M5.Display.width(), M5.Display.height());
  M5.Display.println("Waiting for host stream...");
}

bool readHeader() {
  static const uint8_t SYNC_HEADER[] = {0xAA, 0xBB, 0xCC, 0xDD};
  uint8_t hi = 0;
  while (hi < 4) {
    if (Serial.available()) {
      uint8_t c = Serial.read();
      if (c == SYNC_HEADER[hi]) {
        hi++;
      } else {
        hi = (c == SYNC_HEADER[0]) ? 1 : 0;
      }
    }
  }
  return true;
}

bool readBytes(uint8_t* dst, size_t len) {
  size_t read = 0;
  while (read < len) {
    size_t chunk = Serial.readBytes(dst + read, len - read);
    if (chunk == 0) return false;
    read += chunk;
  }
  return true;
}

void loop() {
  // 1. Read sync header
  if (!readHeader()) return;

  // 2. Read 2-byte sequence number
  uint8_t seqBytes[2];
  if (!readBytes(seqBytes, 2)) return;
  uint16_t seq = ((uint16_t)seqBytes[0] << 8) | seqBytes[1];

  // 3. Read 4-byte payload size
  uint8_t sizeBytes[4];
  if (!readBytes(sizeBytes, 4)) return;
  uint32_t payloadSize = ((uint32_t)sizeBytes[0] << 24) |
                         ((uint32_t)sizeBytes[1] << 16) |
                         ((uint32_t)sizeBytes[2] << 8)  |
                         (uint32_t)sizeBytes[3];

  if (payloadSize == 0 || payloadSize > BUFFER_SIZE) {
    return;
  }

  // 4. Sequence number gap detection -> frame skip
  if (!firstFrame) {
    uint16_t expected = (lastSeq + 1) & SEQ_MASK;
    if (seq != expected) {
      dropCount++;
      // Read and discard payload bytes
      uint8_t discard[64];
      uint32_t remaining = payloadSize;
      while (remaining > 0) {
        size_t chunk = Serial.readBytes(discard, min((uint32_t)64, remaining));
        if (chunk == 0) return;
        remaining -= chunk;
      }
      return;
    }
  }
  firstFrame = false;

  // 5. Read JPEG payload into current buffer
  int bufIdx = activeBuffer;
  uint32_t bytesRead = 0;
  while (bytesRead < payloadSize) {
    size_t chunk = Serial.readBytes(buffers[bufIdx] + bytesRead, payloadSize - bytesRead);
    if (chunk == 0) return;
    bytesRead += chunk;
  }

  // 6. Draw JPEG (while next frame can arrive into the other buffer)
  int drawBuf = bufIdx;
  activeBuffer = 1 - activeBuffer; // Switch buffer for next receive

  M5.Display.startWrite();
  M5.Display.drawJpg(buffers[drawBuf], payloadSize, 0, 0);
  M5.Display.endWrite();

  lastSeq = seq;
  frameCount++;
}
