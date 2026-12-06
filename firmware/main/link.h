#pragma once
/* ローカル PC とのフレーム通信。経路は UART0（CH343 経由）と BLE（ble_link.c）の 2 つ。
 * UART が直近に使われていれば UART を優先し、BLE からの操作は受け付けない（docs/protocol.md）。 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

typedef enum { LINK_UART = 0, LINK_BLE = 1, LINK_COUNT } link_src_t;

/* フレーム受信時のハンドラ。応答が必要なら link_resp() を呼ぶ（要求の来た経路へ返る） */
typedef void (*link_handler_t)(uint8_t type, uint8_t seq, const uint8_t *payload, size_t len);

esp_err_t link_start(int baud, link_handler_t handler);
/* イベント・ログを送る。RESP 以外は UART と（つながっていれば）BLE の両方へ */
void link_send(uint8_t type, uint8_t seq, const uint8_t *payload, size_t len);
/* status + data を 1 フレームで、処理中の要求が来た経路へ返す（ハンドラ内専用） */
void link_resp(uint8_t seq, uint8_t status, const uint8_t *data, size_t len);

/* 経路の受信バイト列を渡す（各経路の受信タスクから） */
void link_feed(link_src_t src, const uint8_t *data, size_t n);
/* ハンドラ内で、処理中の要求が来た経路 */
link_src_t link_current_src(void);
/* 入力を受け付けている経路（最後に操作系のフレームを受けた経路） */
link_src_t link_active(void);
/* UART が直近（UART_PRIORITY_MS 以内）に使われている。この間は BLE からの操作を拒否する */
bool link_uart_active(void);
/* BLE が切断された（BLE で操作中なら全解放する） */
void link_ble_disconnected(void);
