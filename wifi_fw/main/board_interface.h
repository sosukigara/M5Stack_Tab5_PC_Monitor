/*
 * SPDX-FileCopyrightText: 2025 dmatking (m5stack-tab5-video-stream, Apache-2.0)
 *
 * SPDX-License-Identifier: Apache-2.0
 *
 * Board interface for M5Stack Tab5 — video/display only (no audio).
 * Derived from m5stack-tab5-video-stream main/board_m5stack_tab5.c with the
 * ES8388/I2S audio path removed.
 */

#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

void board_init(void);
const char *board_get_name(void);
bool board_has_lcd(void);

void board_lcd_fill(uint16_t color);

int board_lcd_width(void);
int board_lcd_height(void);

void board_lcd_flush(void);
void board_lcd_clear(void);

void board_lcd_set_pixel_raw(int x, int y, uint16_t color);
void board_lcd_set_pixel_rgb(int x, int y, uint8_t r, uint8_t g, uint8_t b);

uint16_t board_lcd_pack_rgb(uint8_t r, uint8_t g, uint8_t b);
uint16_t board_lcd_get_pixel_raw(int x, int y);
void board_lcd_unpack_rgb(uint16_t color, uint8_t *r, uint8_t *g, uint8_t *b);

uint8_t *board_lcd_framebuffer(void);
size_t   board_lcd_framebuffer_size(void);

/* Double-buffered: renders into board_lcd_hw_framebuffer(), then commit() */
uint8_t *board_lcd_hw_framebuffer(void);
void     board_lcd_commit(void);
