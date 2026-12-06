#pragma once
/* 基板の RGB LED（WS2812）で状態を表示する。
 *   操作先: 緑=ローカル / 青=リモート / 黄=手元アプリなし
 *   赤=リモート PC と USB 未接続、ゆっくり明滅=USB サスペンド中
 *   点滅=ストレージのアクセス中、赤い一瞬の点灯=リンクの受信エラー、紫の点滅=BLE ペアリング受付中 */
#include <stdbool.h>
#include <stdint.h>

typedef enum { FOCUS_LOCAL = 0, FOCUS_REMOTE = 1, FOCUS_NONE = 2 } focus_t;

void status_led_start(void);
void status_led_focus(focus_t f);
void status_led_host_seen(void);   /* ホストから有効なフレームを受けた */
void status_led_usb(bool mounted, bool suspended);
void status_led_activity(void);    /* ストレージの読み書き */
void status_led_error(void);       /* リンクの受信エラー */
void status_led_pairing(int64_t until_us); /* この時刻（esp_timer）まで BLE ペアリング受付中。0 で終了 */
