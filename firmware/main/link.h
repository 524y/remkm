#pragma once
/* ローカル PC とのフレーム通信。経路は UART0（CH343 経由）と BLE（ble_link.c）の 2 つ。
 * UART が直近に使われていれば UART を優先し、BLE からの操作は受け付けない（docs/protocol.md）。 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

typedef enum { LINK_UART = 0, LINK_BLE = 1, LINK_COUNT } link_src_t;

/* 要求の処理関数。応答が必要なら link_resp() を呼ぶ（要求の来た経路へ返る）。len は表の min_len 以上 */
typedef void (*link_cmd_fn_t)(uint8_t seq, const uint8_t *payload, size_t len);

/* 要求の扱い（link_cmd_t.flags） */
enum {
    LINK_CMD_INPUT = 1 << 0,     /* 応答のない入力系。拒否・長さ不足のときは黙って捨てる */
    LINK_CMD_ANY_LINK = 1 << 1,  /* UART 優先の間も BLE から受け付ける（問い合わせ） */
    LINK_CMD_UART_ONLY = 1 << 2, /* BLE からは DENIED */
    LINK_CMD_ACTIVATE = 1 << 3,  /* 届いた経路を入力の受付先にする（変わるときは全解放） */
};

/* 1 つのフレーム種別についての決まり。種別を足すときはこの表（main.c）に 1 行足す */
typedef struct {
    uint8_t type;
    uint8_t flags;
    uint8_t min_len; /* payload の最小の長さ。足りなければ BAD_REQUEST（入力系は捨てる） */
    link_cmd_fn_t fn;
} link_cmd_t;

/* cmds は呼び出し側が持ち続ける（静的な表） */
esp_err_t link_start(int baud, const link_cmd_t *cmds, size_t ncmds);
/* イベント・ログを送る。RESP 以外は UART と（つながっていれば）BLE の両方へ */
void link_send(uint8_t type, uint8_t seq, const uint8_t *payload, size_t len);
/* status + data を 1 フレームで、処理中の要求が来た経路へ返す（ハンドラ内専用） */
void link_resp(uint8_t seq, uint8_t status, const uint8_t *data, size_t len);

/* 経路の受信バイト列を渡す（各経路の受信タスクから） */
void link_feed(link_src_t src, const uint8_t *data, size_t n);
/* ハンドラ内で、処理中の要求が来た経路 */
link_src_t link_current_src(void);
/* 入力を受け付けている経路（最後に LINK_CMD_ACTIVATE のフレームを受けた経路） */
link_src_t link_active(void);
/* UART が直近（UART_PRIORITY_MS 以内）に使われている。この間は BLE からの操作を拒否する */
bool link_uart_active(void);
/* BLE が切断された（BLE で操作中なら全解放する） */
void link_ble_disconnected(void);
