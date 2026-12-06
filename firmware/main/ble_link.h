#pragma once
/* BLE（NimBLE, GATT）によるローカル PC との経路。フレームのバイト列をそのまま運ぶ（docs/protocol.md）。
 * ペアリングは UART から BLE_PAIR を受けた後の一定時間だけ受け付け、パスキーは UART で渡す。 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"
#include "sdkconfig.h"

#define BLE_PAIR_WINDOW_S 60
#define BLE_MAX_BONDS CONFIG_BT_NIMBLE_MAX_BONDS  /* ボンドできる手元 PC の数 */

typedef struct {
    bool connected;
    bool secure;          /* 暗号化・認証済み・ボンド済みのリンク */
    uint8_t bonds;        /* 保存しているボンドの数（0..BLE_MAX_BONDS） */
    uint8_t pair_left_s;  /* ペアリング受付の残り秒数（0 = 受付なし） */
    uint16_t mtu;
    uint16_t conn_itvl;   /* 1.25 ms 単位 */
    uint8_t addr_type;
    uint8_t addr[6];      /* 表記順（MSB が先頭） */
    uint8_t peer[6];      /* 接続中の相手の識別アドレス（表記順。未接続なら 0） */
    uint8_t n_bonded;
    uint8_t bonded[BLE_MAX_BONDS][6]; /* ボンド済みの相手の識別アドレス（表記順） */
} ble_link_status_t;

esp_err_t ble_link_start(void);
/* 暗号化済みで通知を購読しているリンクがある */
bool ble_link_ready(void);
/* エンコード済みのフレームを送る。droppable なら空きがなければ捨てる（ログ用） */
void ble_link_send(const uint8_t *data, size_t n, bool droppable);
/* ペアリングを BLE_PAIR_WINDOW_S 秒受け付ける（ボンドを 1 台足す。ほかのボンドは消さない）。
 * expect（表記順 6 バイト）を渡すと、その識別アドレス以外とのペアリングは取り消す。expect がボンド済みなら
 * そのボンドを消してから受け付ける（ペアリングし直し）。ボンドが上限なら ESP_ERR_NO_MEM で、受付を始めない */
esp_err_t ble_link_pair_start(const uint8_t *expect, uint32_t *passkey);
/* addr（表記順）のボンドを消し、その相手とつながっていれば切断する。ボンドがなければ ESP_ERR_NOT_FOUND。
 * addr が NULL ならすべてのボンドを消して切断する */
esp_err_t ble_link_unpair(const uint8_t *addr);
void ble_link_get_status(ble_link_status_t *st);
