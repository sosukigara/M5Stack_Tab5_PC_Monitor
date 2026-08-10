#include <Arduino.h>
#include <M5Unified.h>

// Protocol v2: [MAGIC 4B 0xAA 0xBB 0xCC 0xDD][VER 1B][SEQ 2B BE][SIZE 4B BE][CRC16 2B BE][PAYLOAD]
// CRC16 = CRC-16/CCITT-FALSE over (SEQ + SIZE + PAYLOAD)

static const uint32_t BUFFER_SIZE = 512 * 1024;
static const uint32_t RX_BUFFER_SIZE = 256 * 1024;
static const uint16_t SEQ_MASK = 0xFFFF;
static const uint8_t PROTOCOL_VERSION = 0x02;

uint8_t* buffers[2];
int activeBuffer = 0;

volatile uint16_t lastSeq = 0;
volatile bool firstFrame = true;
volatile uint32_t frameCount = 0;
volatile uint32_t dropCount = 0;

static uint16_t crc16_ccitt_false(uint16_t crc, const uint8_t* data, size_t len) {
  while (len--) {
    crc ^= (*data++) << 8;
    for (int i = 0; i < 8; i++) {
      crc = (crc & 0x8000) ? ((crc << 1) ^ 0x1021) : (crc << 1);
    }
  }
  return crc;
}

void setup() {
  auto cfg = M5.config();
  M5.begin(cfg);

  M5.Display.setRotation(1);
  M5.Display.clear(TFT_BLACK);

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
  M5.Display.println("M5Stack PC Monitor Ready v2");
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
  if (!readHeader()) return;

  uint8_t verBytes[1];
  if (!readBytes(verBytes, 1)) return;
  if (verBytes[0] != PROTOCOL_VERSION) return;

  uint8_t seqBytes[2];
  if (!readBytes(seqBytes, 2)) return;
  uint16_t seq = ((uint16_t)seqBytes[0] << 8) | seqBytes[1];

  uint8_t sizeBytes[4];
  if (!readBytes(sizeBytes, 4)) return;
  uint32_t payloadSize = ((uint32_t)sizeBytes[0] << 24) |
                         ((uint32_t)sizeBytes[1] << 16) |
                         ((uint32_t)sizeBytes[2] << 8)  |
                         (uint32_t)sizeBytes[3];

  uint8_t crcBytes[2];
  if (!readBytes(crcBytes, 2)) return;
  uint16_t recvCrc = ((uint16_t)crcBytes[0] << 8) | crcBytes[1];

  if (payloadSize == 0 || payloadSize > BUFFER_SIZE) {
    return;
  }

  int bufIdx = activeBuffer;
  uint32_t bytesRead = 0;
  while (bytesRead < payloadSize) {
    size_t chunk = Serial.readBytes(buffers[bufIdx] + bytesRead, payloadSize - bytesRead);
    if (chunk == 0) return;
    bytesRead += chunk;
  }

  uint8_t head[6];
  head[0] = seqBytes[0];
  head[1] = seqBytes[1];
  head[2] = sizeBytes[0];
  head[3] = sizeBytes[1];
  head[4] = sizeBytes[2];
  head[5] = sizeBytes[3];
  uint16_t calcCrc = crc16_ccitt_false(0xFFFF, head, 6);
  calcCrc = crc16_ccitt_false(calcCrc, buffers[bufIdx], payloadSize);

  if (calcCrc != recvCrc) {
    dropCount++;
    return;
  }

  if (!firstFrame) {
    uint16_t expected = (lastSeq + 1) & SEQ_MASK;
    if (seq != expected) {
      dropCount++;
    }
  }
  firstFrame = false;

  int drawBuf = bufIdx;
  activeBuffer = 1 - activeBuffer;

  M5.Display.startWrite();
  M5.Display.drawJpg(buffers[drawBuf], payloadSize, 0, 0);
  M5.Display.endWrite();

  lastSeq = seq;
  frameCount++;
}
