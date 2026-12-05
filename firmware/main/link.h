#pragma once
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/* フレーム受信時のハンドラ。応答が必要なら link_send(T_RESP, seq, ...) を呼ぶ */
typedef void (*link_handler_t)(uint8_t type, uint8_t seq, const uint8_t *payload, size_t len);

esp_err_t link_start(int baud, link_handler_t handler);
void link_send(uint8_t type, uint8_t seq, const uint8_t *payload, size_t len);
/* status + data を 1 フレームで返す */
void link_resp(uint8_t seq, uint8_t status, const uint8_t *data, size_t len);
