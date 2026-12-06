#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

typedef void (*usb_led_cb_t)(uint8_t leds);
typedef void (*usb_state_cb_t)(bool mounted, bool suspended);

/* USB 構成（MSC_ENABLE の値と同じ）。PID はそれぞれ 4A10 / 4A11 / 4A12。NONE は USB をまだ始めていない */
typedef enum { USB_MODE_KM = 0, USB_MODE_KM_MSC = 1, USB_MODE_KM_MSC_CDC = 2, USB_MODE_COUNT, USB_MODE_NONE = 0xFF } usb_mode_t;

/* 起動時に 1 回。キューと送信タスクを用意するだけで、USB はまだ始めない（リモートからは何も見えない） */
void usb_km_init(usb_led_cb_t led_cb, usb_state_cb_t state_cb);
/* USB を止める（リモートからは抜かれたように見える）。始めていなければ何もしない */
void usb_km_stop(void);
/* USB を mode で始める。別の構成で始めてあれば止めてから作り直す。
 * MSC のクラスの準備（storage_init）は止めた後・始める前に、CDC（cdc_relay_start）は始めた後に呼び出し側が行う */
esp_err_t usb_km_set_mode(usb_mode_t mode);
usb_mode_t usb_km_mode(void);

void usb_km_kbd(uint8_t mods, const uint8_t keys[6]);
void usb_km_mouse_rel(uint8_t buttons, int16_t dx, int16_t dy, int8_t wheel, int8_t pan);
void usb_km_mouse_abs(uint8_t buttons, uint16_t x, uint16_t y, int8_t wheel, int8_t pan);
/* Consumer Control（HID usage page 0x0C）。0 = なし */
void usb_km_consumer(uint16_t u1, uint16_t u2);
/* System Control（Generic Desktop 0xA0..0xB7）。0 = なし */
void usb_km_system(uint8_t u1, uint8_t u2);
void usb_km_release_all(void);
/* 最後にホストから有効フレームを受けた時刻を通知（キープアライブ） */
void usb_km_touch(void);

bool usb_km_mounted(void);
uint8_t usb_km_leds(void);
