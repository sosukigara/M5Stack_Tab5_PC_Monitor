/*
 * SPDX-FileCopyrightText: 2026 tab5-pc-monitor
 *
 * SPDX-License-Identifier: Apache-2.0
 *
 * M5Stack Tab5 PC monitor — WiFi firmware.
 *
 * The Tab5 boots as a soft-AP and runs a TCP server. The PC host connects
 * and pushes JPEG frames in the v2 frame format:
 *
 *   [MAGIC 4B 0xAA 0xBB 0xCC 0xDD][VER 1B 0x02][SEQ u16 BE][SIZE u32 BE]
 *   [CRC16 u16 BE][PAYLOAD]
 *
 * CRC16 = CRC-16/CCITT-FALSE over (VER + SEQ + SIZE + PAYLOAD).
 *
 * Pipeline (latest-frame-wins):
 *   tcp_task (core 1):  recv frame -> CRC check -> ready queue
 *   decode task (core 0): HW JPEG decode (RGB565) -> PPA 90deg rotate
 *                         -> DPI framebuffer (720x1280) -> commit
 */

#include <stdatomic.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <unistd.h>

#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

#include "driver/jpeg_decode.h"
#include "driver/ppa.h"
#include "esp_cache.h"
#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_hosted.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_wifi_netif.h"
#include "esp_private/wifi.h"
#include "nvs_flash.h"

#include "board_interface.h"

static const char *TAG = "APP";

/* ---------------- Frame protocol (v2) ---------------- */
#define FRAME_MAGIC0  0xAA
#define FRAME_MAGIC1  0xBB
#define FRAME_MAGIC2  0xCC
#define FRAME_MAGIC3  0xDD
#define FRAME_VERSION 0x02
#define FRAME_HDR_LEN 13 /* magic4 + ver1 + seq2 + size4 + crc2 */

/* ---------------- Video pipeline ---------------- */
#define SRC_W  1280
#define SRC_H  720

#define DST_W  720
#define DST_H  1280

#define LBX  ((DST_W - SRC_H) / 2)  /* 0 for 1280x720 -> 90deg */
#define LBY  ((DST_H - SRC_W) / 2)  /* 0 for 1280x720 -> 90deg */

#define JPEG_IN_MAX   (128 * 1024)
#define PIPELINE_SLOTS 16

static uint8_t      *s_jpeg_in[PIPELINE_SLOTS];
static size_t        s_jpeg_len[PIPELINE_SLOTS];
static QueueHandle_t s_free_q;
static QueueHandle_t s_ready_q;

static _Atomic uint32_t s_frames_rx      = 0;
static _Atomic uint32_t s_frames_crc_bad = 0;
static _Atomic uint32_t s_frames_skipped = 0; /* dropped old frames */

/* ---------------- CRC-16/CCITT-FALSE (matches host_monitor.py) ---------------- */
static uint16_t crc16_ccitt_false(uint16_t crc, const uint8_t *data, size_t len)
{
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int b = 0; b < 8; b++) {
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021) : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

/* ---------------- Soft-AP (esp_wifi_remote netif pattern from M5Tab5-UserDemo) ---------------- */
static bool s_wifi_ap_netif_started = false;

static void wifi_remote_ap_start_handler(void *arg, esp_event_base_t base,
                                         int32_t event_id, void *data)
{
    esp_netif_t *netif = (esp_netif_t *)arg;
    if (s_wifi_ap_netif_started || esp_netif_is_netif_up(netif)) {
        ESP_LOGW(TAG, "ignore duplicate Wi-Fi AP start event");
        return;
    }

    wifi_netif_driver_t driver = (wifi_netif_driver_t)esp_netif_get_io_driver(netif);
    uint8_t mac[6];
    esp_err_t ret = esp_wifi_get_if_mac(driver, mac);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "esp_wifi_get_if_mac failed: %s", esp_err_to_name(ret));
        return;
    }

    if (esp_wifi_is_if_ready_when_started(driver)) {
        ret = esp_wifi_register_if_rxcb(driver, esp_netif_receive, netif);
        if (ret != ESP_OK) {
            ESP_LOGE(TAG, "esp_wifi_register_if_rxcb failed: %s", esp_err_to_name(ret));
            return;
        }
    }

    ret = esp_wifi_internal_reg_netstack_buf_cb(esp_netif_netstack_buf_ref,
                                                esp_netif_netstack_buf_free);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "netstack cb register failed: %s", esp_err_to_name(ret));
        return;
    }

    esp_netif_set_mac(netif, mac);
    esp_netif_action_start(netif, base, event_id, data);
    s_wifi_ap_netif_started = true;
}

static void wifi_remote_ap_stop_handler(void *arg, esp_event_base_t base,
                                        int32_t event_id, void *data)
{
    esp_netif_t *netif = (esp_netif_t *)arg;
    if (!s_wifi_ap_netif_started && !esp_netif_is_netif_up(netif)) {
        ESP_LOGW(TAG, "ignore duplicate Wi-Fi AP stop event");
        return;
    }
    esp_netif_action_stop(netif, base, event_id, data);
    s_wifi_ap_netif_started = false;
}

static esp_netif_t *create_wifi_remote_ap_netif(void)
{
    esp_netif_config_t cfg = ESP_NETIF_DEFAULT_WIFI_AP();
    esp_netif_t *netif = esp_netif_new(&cfg);
    assert(netif);

    ESP_ERROR_CHECK(esp_netif_attach_wifi_ap(netif));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_AP_START,
                                               wifi_remote_ap_start_handler, netif));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_AP_STOP,
                                               wifi_remote_ap_stop_handler, netif));
    return netif;
}

static void wifi_init_softap(void)
{
    /* esp_hosted 1.4.0: esp_hosted_init() runs automatically via the
     * constructor attribute, and esp_wifi_init() below blocks until the
     * ESP32-C6 co-processor transport is up (esp_hosted_reconfigure). */
    ESP_LOGI(TAG, "Initializing WiFi (ESP32-C6 co-processor)...");

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    create_wifi_remote_ap_netif();

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));

    wifi_config_t wifi_config = { 0 };
    strncpy((char *)wifi_config.ap.ssid, CONFIG_AP_SSID, sizeof(wifi_config.ap.ssid));
    if (strlen(CONFIG_AP_PASS) > 0) {
        strncpy((char *)wifi_config.ap.password, CONFIG_AP_PASS, sizeof(wifi_config.ap.password));
        wifi_config.ap.authmode = WIFI_AUTH_WPA2_PSK;
    } else {
        wifi_config.ap.authmode = WIFI_AUTH_OPEN;
    }
    wifi_config.ap.ssid_len     = strlen(CONFIG_AP_SSID);
    wifi_config.ap.max_connection = 1;

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_AP));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP, &wifi_config));
    ESP_ERROR_CHECK(esp_wifi_start());

    ESP_LOGI(TAG, "Wi-Fi AP started. SSID:'%s' pass:'%s'", CONFIG_AP_SSID, CONFIG_AP_PASS);
}

/* ---------------- TCP frame receiver ---------------- */
static int recv_full(int fd, uint8_t *buf, size_t len)
{
    size_t got = 0;
    while (got < len) {
        ssize_t n = recv(fd, buf + got, len - got, 0);
        if (n <= 0) return -1;
        got += (size_t)n;
    }
    return 0;
}

static void tcp_server_task(void *arg)
{
    (void)arg;

    int listen_fd = socket(AF_INET, SOCK_STREAM, 0);
    assert(listen_fd >= 0);

    int yes = 1;
    setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));

    struct sockaddr_in addr = {
        .sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_ANY),
        .sin_port = htons(CONFIG_TCP_PORT),
    };
    ESP_ERROR_CHECK(bind(listen_fd, (struct sockaddr *)&addr, sizeof(addr)));
    ESP_ERROR_CHECK(listen(listen_fd, 1));
    ESP_LOGI(TAG, "TCP server listening on port %d", CONFIG_TCP_PORT);

    while (1) {
        struct sockaddr_in peer;
        socklen_t peer_len = sizeof(peer);
        int fd = accept(listen_fd, (struct sockaddr *)&peer, &peer_len);
        if (fd < 0) {
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }
        ESP_LOGI(TAG, "Client connected");

        int nodelay = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));

        struct timeval tv = { .tv_sec = 0, .tv_usec = 500000 };
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

        while (1) {
            uint8_t hdr[FRAME_HDR_LEN];
            if (recv_full(fd, hdr, sizeof(hdr)) < 0) break;

            if (hdr[0] != FRAME_MAGIC0 || hdr[1] != FRAME_MAGIC1 ||
                hdr[2] != FRAME_MAGIC2 || hdr[3] != FRAME_MAGIC3) {
                ESP_LOGW(TAG, "bad magic, dropping connection");
                break;
            }
            if (hdr[4] != FRAME_VERSION) {
                ESP_LOGW(TAG, "unsupported version 0x%02x", hdr[4]);
                break;
            }

            uint32_t size = ((uint32_t)hdr[7] << 24) | ((uint32_t)hdr[8] << 16) |
                            ((uint32_t)hdr[9] << 8) | (uint32_t)hdr[10];
            uint16_t crc_rx = ((uint16_t)hdr[11] << 8) | hdr[12];

            if (size == 0 || size > JPEG_IN_MAX) {
                ESP_LOGW(TAG, "bad size %u", (unsigned)size);
                break;
            }

            uint8_t slot;
            if (xQueueReceive(s_free_q, &slot, pdMS_TO_TICKS(100)) != pdTRUE) {
                /* Pipeline saturated: wait for the decoder to catch up.
                 * TCP window backpressure throttles the host. */
                xQueueReceive(s_free_q, &slot, portMAX_DELAY);
            }

            if (recv_full(fd, s_jpeg_in[slot], size) < 0) {
                xQueueSend(s_free_q, &slot, 0);
                break;
            }

            uint16_t crc = crc16_ccitt_false(0xFFFF, &hdr[4], 7);
            crc = crc16_ccitt_false(crc, s_jpeg_in[slot], size);
            if (crc != crc_rx) {
                atomic_fetch_add(&s_frames_crc_bad, 1);
                xQueueSend(s_free_q, &slot, 0);
                continue;
            }

            atomic_fetch_add(&s_frames_rx, 1);
            s_jpeg_len[slot] = size;
            xQueueSend(s_ready_q, &slot, portMAX_DELAY);
        }

        close(fd);
        ESP_LOGI(TAG, "Client disconnected");
    }
}

/* ---------------- JPEG decode + PPA rotate + display ---------------- */
static void video_decode_task(void *arg)
{
    (void)arg;

    jpeg_decode_memory_alloc_cfg_t out_cfg = {
        .buffer_direction = JPEG_DEC_ALLOC_OUTPUT_BUFFER,
    };
    size_t jpeg_out_size = 0;
    uint8_t *jpeg_out = (uint8_t *)jpeg_alloc_decoder_mem(
        SRC_W * SRC_H * 2, &out_cfg, &jpeg_out_size);
    assert(jpeg_out && "JPEG output buffer allocation failed");

    jpeg_decode_engine_cfg_t eng_cfg = { .timeout_ms = 1000 };
    jpeg_decoder_handle_t jpd;
    ESP_ERROR_CHECK(jpeg_new_decoder_engine(&eng_cfg, &jpd));

    ppa_client_handle_t ppa_srm;
    ppa_client_config_t ppa_cfg = {
        .oper_type = PPA_OPERATION_SRM,
        .max_pending_trans_num = 1,
    };
    ESP_ERROR_CHECK(ppa_register_client(&ppa_cfg, &ppa_srm));

    assert(board_lcd_hw_framebuffer() || board_lcd_framebuffer());

    uint32_t frames_disp = 0;
    ESP_LOGI(TAG, "Video decode task running (%dx%d -> %dx%d, offset %d,%d)",
             SRC_W, SRC_H, DST_W, DST_H, LBX, LBY);

    while (1) {
        uint8_t slot;
        xQueueReceive(s_ready_q, &slot, portMAX_DELAY);

        /* Latest-frame-wins: drain stale frames queued behind this one. */
        uint8_t stale;
        while (xQueueReceive(s_ready_q, &stale, 0) == pdTRUE) {
            xQueueSend(s_free_q, &stale, 0);
            atomic_fetch_add(&s_frames_skipped, 1);
        }

        jpeg_decode_cfg_t dec = {
            .output_format = JPEG_DECODE_OUT_FORMAT_RGB565,
            .rgb_order     = JPEG_DEC_RGB_ELEMENT_ORDER_BGR,
            .conv_std      = JPEG_YUV_RGB_CONV_STD_BT601,
        };
        uint32_t out_used = 0;
        esp_err_t err = jpeg_decoder_process(jpd, &dec,
                                             s_jpeg_in[slot], s_jpeg_len[slot],
                                             jpeg_out, jpeg_out_size, &out_used);
        xQueueSend(s_free_q, &slot, 0);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "JPEG decode failed: %s", esp_err_to_name(err));
            continue;
        }

        uint8_t *backbuf = board_lcd_hw_framebuffer();
        if (!backbuf) backbuf = board_lcd_framebuffer();

        ppa_srm_oper_config_t srm = {
            .in = {
                .buffer         = jpeg_out,
                .pic_w          = SRC_W,
                .pic_h          = SRC_H,
                .block_w        = SRC_W,
                .block_h        = SRC_H,
                .block_offset_x = 0,
                .block_offset_y = 0,
                .srm_cm         = PPA_SRM_COLOR_MODE_RGB565,
            },
            .out = {
                .buffer         = backbuf,
                .buffer_size    = DST_W * DST_H * 2,
                .pic_w          = DST_W,
                .pic_h          = DST_H,
                .block_offset_x = LBX,
                .block_offset_y = LBY,
                .srm_cm         = PPA_SRM_COLOR_MODE_RGB565,
            },
            .rotation_angle = PPA_SRM_ROTATION_ANGLE_90,
            .scale_x        = 1.0f,
            .scale_y        = 1.0f,
            .mirror_x       = false,
            .mirror_y       = false,
            .mode           = PPA_TRANS_MODE_BLOCKING,
        };
        esp_err_t ppa_err = ppa_do_scale_rotate_mirror(ppa_srm, &srm);
        if (ppa_err != ESP_OK) {
            ESP_LOGW(TAG, "PPA rotate failed: %s", esp_err_to_name(ppa_err));
            continue;
        }

        board_lcd_commit();

        frames_disp++;
        if ((frames_disp % 60) == 0) {
            ESP_LOGI(TAG, "disp=%u rx=%u crc_bad=%u skipped=%u",
                     (unsigned)frames_disp,
                     (unsigned)atomic_load(&s_frames_rx),
                     (unsigned)atomic_load(&s_frames_crc_bad),
                     (unsigned)atomic_load(&s_frames_skipped));
        }
    }
}

/* ---------------- main ---------------- */
void app_main(void)
{
    ESP_LOGI(TAG, "M5Stack Tab5 PC monitor (WiFi) starting");
    board_init();

    wifi_init_softap();

    jpeg_decode_memory_alloc_cfg_t in_cfg = {
        .buffer_direction = JPEG_DEC_ALLOC_INPUT_BUFFER,
    };
    for (int i = 0; i < PIPELINE_SLOTS; i++) {
        size_t sz = 0;
        s_jpeg_in[i] = (uint8_t *)jpeg_alloc_decoder_mem(JPEG_IN_MAX, &in_cfg, &sz);
        assert(s_jpeg_in[i] && "JPEG pipeline buffer allocation failed");
    }
    s_free_q  = xQueueCreate(PIPELINE_SLOTS, sizeof(uint8_t));
    s_ready_q = xQueueCreate(PIPELINE_SLOTS, sizeof(uint8_t));
    for (uint8_t i = 0; i < PIPELINE_SLOTS; i++)
        xQueueSend(s_free_q, &i, 0);

    xTaskCreatePinnedToCore(tcp_server_task,   "tcp_rx",  8192, NULL, 4, NULL, 1);
    xTaskCreatePinnedToCore(video_decode_task, "vid_dec", 8192, NULL, 5, NULL, 0);
}
