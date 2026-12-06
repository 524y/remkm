/* ローカル PC とのフレーム通信（UART0 / BLE）と経路の調停。docs/protocol.md 参照 */
#include "link.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include "ble_link.h"
#include "driver/uart.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "frame.h"
#include "proto.h"
#include "status_led.h"
#include "usb_km.h"

#define LINK_UART_NUM UART_NUM_0

static const char *TAG = "link";

#define UART_PRIORITY_US (3000 * 1000) /* 手元アプリは 1 秒ごとに FOCUS を送る */

static SemaphoreHandle_t s_tx_lock;
static SemaphoreHandle_t s_dispatch_lock;
static QueueHandle_t s_uart_q;
static const link_cmd_t *s_cmds;
static size_t s_ncmds;
static uint8_t s_tx_body[FRAME_MAX_BODY];
static uint8_t s_tx_enc[FRAME_MAX_ENCODED + 2];
static uint8_t s_rx_body[FRAME_MAX_BODY]; /* s_dispatch_lock で保護 */
static volatile link_src_t s_cur = LINK_UART;
static volatile link_src_t s_active = LINK_UART;
static volatile int64_t s_uart_seen = -UART_PRIORITY_US;

typedef struct {
    uint8_t raw[FRAME_MAX_ENCODED + 16];
    size_t rlen;
    bool overflow;
} parser_t;
static parser_t s_parsers[LINK_COUNT];

static const char *const SRC_NAME[LINK_COUNT] = {"uart", "ble"};

#define DST_UART (1u << LINK_UART)
#define DST_BLE (1u << LINK_BLE)

static void send_to(unsigned dst, bool droppable, uint8_t type, uint8_t seq, const uint8_t *payload, size_t len)
{
    if (len > FRAME_MAX_PAYLOAD || !s_tx_lock) {
        return;
    }
    /* ログは待たない（BLE の送信待ちと NimBLE ホストタスク内のログが互いに待つのを避ける） */
    if (xSemaphoreTake(s_tx_lock, droppable ? pdMS_TO_TICKS(10) : portMAX_DELAY) != pdTRUE) {
        return;
    }
    s_tx_body[0] = type;
    s_tx_body[1] = seq;
    if (len) {
        memcpy(&s_tx_body[2], payload, len);
    }
    uint16_t crc = crc16_ccitt(s_tx_body, len + 2);
    s_tx_body[len + 2] = crc & 0xFF;
    s_tx_body[len + 3] = crc >> 8;
    s_tx_enc[0] = 0;
    size_t n = cobs_encode(s_tx_body, len + 4, &s_tx_enc[1]);
    s_tx_enc[n + 1] = 0;
    if (dst & DST_UART) {
        uart_write_bytes(LINK_UART_NUM, s_tx_enc, n + 2);
    }
    if ((dst & DST_BLE) && ble_link_ready()) {
        /* UART が使われている間、BLE 側は操作できない（BUSY）ので、両方へ送るもの（イベント）は BLE の送信待ちを
         * しない。待つと s_tx_lock を持ったままになり、CDC の中継や UART の応答まで BLE の速さに縛られる */
        bool both = (dst & DST_UART) != 0;
        ble_link_send(s_tx_enc, n + 2, droppable || (both && link_uart_active()));
    }
    xSemaphoreGive(s_tx_lock);
}

void link_send(uint8_t type, uint8_t seq, const uint8_t *payload, size_t len)
{
    send_to(DST_UART | DST_BLE, false, type, seq, payload, len);
}

void link_resp(uint8_t seq, uint8_t status, const uint8_t *data, size_t len)
{
    static uint8_t buf[FRAME_MAX_PAYLOAD];
    static SemaphoreHandle_t lock;
    if (!lock) {
        lock = xSemaphoreCreateMutex();
    }
    if (len > FRAME_MAX_PAYLOAD - 1) {
        len = FRAME_MAX_PAYLOAD - 1;
    }
    xSemaphoreTake(lock, portMAX_DELAY);
    buf[0] = status;
    if (len) {
        memcpy(&buf[1], data, len);
    }
    send_to(1u << s_cur, false, T_RESP, seq, buf, len + 1);
    xSemaphoreGive(lock);
}

link_src_t link_current_src(void) { return s_cur; }
link_src_t link_active(void) { return s_active; }
bool link_uart_active(void) { return esp_timer_get_time() - s_uart_seen < UART_PRIORITY_US; }

void link_ble_disconnected(void)
{
    if (s_active == LINK_BLE) {
        ESP_LOGI(TAG, "ble disconnected: release all");
        usb_km_release_all();
    }
}

static const link_cmd_t *find_cmd(uint8_t type)
{
    for (size_t i = 0; i < s_ncmds; i++) {
        if (s_cmds[i].type == type) {
            return &s_cmds[i];
        }
    }
    return NULL;
}

/* 表（link_cmd_t）に従って、経路の調停と長さの検査をしてから処理関数を呼ぶ */
static void dispatch(link_src_t src, uint8_t type, uint8_t seq, const uint8_t *p, size_t len)
{
    if (src == LINK_UART) {
        s_uart_seen = esp_timer_get_time();
    }
    s_cur = src;
    const link_cmd_t *c = find_cmd(type);
    if (!c) {
        if (type < T_RESP) { /* デバイス → ホストの種別が誤って届いたときは応答しない */
            link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        }
        return;
    }
    bool input = c->flags & LINK_CMD_INPUT;
    if (src == LINK_BLE && (c->flags & LINK_CMD_UART_ONLY)) { /* ペアリング等は有線でつないだ手元 PC からだけ */
        if (!input) {
            link_resp(seq, ST_DENIED, NULL, 0);
        }
        return;
    }
    if (src == LINK_BLE && !(c->flags & LINK_CMD_ANY_LINK) && link_uart_active()) { /* UART 優先 */
        if (!input) {
            link_resp(seq, ST_BUSY, NULL, 0);
        }
        return;
    }
    if (len < c->min_len) {
        if (!input) {
            link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        }
        return;
    }
    if ((c->flags & LINK_CMD_ACTIVATE) && src != s_active) {
        ESP_LOGI(TAG, "active link: %s -> %s", SRC_NAME[s_active], SRC_NAME[src]);
        s_active = src;
        usb_km_release_all(); /* 前の経路で押されたままのキーを残さない */
    }
    usb_km_touch(); /* キープアライブ */
    status_led_host_seen();
    c->fn(seq, p, len);
}

/* ログ行の重要度（ESP_LOG の先頭 1 文字）。BLE には警告以上だけ送る */
static bool log_important(const char *s, size_t n)
{
    return n && (s[0] == 'E' || s[0] == 'W');
}

/* ESP_LOG を LOG フレームとして送る */
static int log_vprintf(const char *fmt, va_list ap)
{
    char buf[200];
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    if (n <= 0) {
        return n;
    }
    size_t len = n < (int)sizeof(buf) ? (size_t)n : sizeof(buf) - 1;
    while (len && (buf[len - 1] == '\n' || buf[len - 1] == '\r')) {
        len--;
    }
    if (len && !xPortInIsrContext()) {
        unsigned dst = DST_UART | (log_important(buf, len) ? DST_BLE : 0);
        send_to(dst, true, T_LOG, 0, (const uint8_t *)buf, len);
    }
    return n;
}

void link_feed(link_src_t src, const uint8_t *data, size_t n)
{
    parser_t *ps = &s_parsers[src];
    for (size_t i = 0; i < n; i++) {
        uint8_t c = data[i];
        if (c != 0) {
            if (ps->rlen < sizeof(ps->raw)) {
                ps->raw[ps->rlen++] = c;
            } else {
                ps->overflow = true;
            }
            continue;
        }
        if (ps->rlen && ps->overflow) {
            ESP_LOGW(TAG, "%s: frame too long (%u)", SRC_NAME[src], (unsigned)ps->rlen);
            status_led_error();
        } else if (ps->rlen) {
            xSemaphoreTake(s_dispatch_lock, portMAX_DELAY);
            int bl = cobs_decode(ps->raw, ps->rlen, s_rx_body, sizeof(s_rx_body));
            if (bl >= 4) {
                uint16_t crc = s_rx_body[bl - 2] | (s_rx_body[bl - 1] << 8);
                if (crc16_ccitt(s_rx_body, bl - 2) == crc) {
                    dispatch(src, s_rx_body[0], s_rx_body[1], &s_rx_body[2], bl - 4);
                } else {
                    ESP_LOGW(TAG, "%s: crc mismatch (len %d)", SRC_NAME[src], bl);
                    status_led_error();
                }
            } else {
                ESP_LOGW(TAG, "%s: bad cobs (raw %u)", SRC_NAME[src], (unsigned)ps->rlen);
                status_led_error();
            }
            xSemaphoreGive(s_dispatch_lock);
        }
        ps->rlen = 0;
        ps->overflow = false;
    }
}

static void rx_task(void *arg)
{
    uint8_t chunk[256];
    for (;;) {
        /* 1 バイト届くまで待ち、その後は届いている分だけ読む（まとめ待ちしない） */
        int n = uart_read_bytes(LINK_UART_NUM, chunk, 1, portMAX_DELAY);
        if (n == 1) {
            size_t avail = 0;
            uart_get_buffered_data_len(LINK_UART_NUM, &avail);
            if (avail > sizeof(chunk) - 1) avail = sizeof(chunk) - 1;
            if (avail) {
                int m = uart_read_bytes(LINK_UART_NUM, chunk + 1, avail, 0);
                if (m > 0) n += m;
            }
        }
        if (n > 0) {
            link_feed(LINK_UART, chunk, n);
        }
    }
}

/* UART ドライバのエラー（FIFO あふれ等）をログに出す */
static void uart_evt_task(void *arg)
{
    uart_event_t ev;
    for (;;) {
        if (xQueueReceive(s_uart_q, &ev, portMAX_DELAY) && ev.type != UART_DATA) {
            ESP_LOGW(TAG, "uart event %d", ev.type);
        }
    }
}

esp_err_t link_start(int baud, const link_cmd_t *cmds, size_t ncmds)
{
    s_cmds = cmds;
    s_ncmds = ncmds;
    s_tx_lock = xSemaphoreCreateMutex();
    s_dispatch_lock = xSemaphoreCreateMutex();
    uart_config_t cfg = {
        .baud_rate = baud,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_driver_install(LINK_UART_NUM, 8192, 8192, 16, &s_uart_q, 0));
    ESP_ERROR_CHECK(uart_param_config(LINK_UART_NUM, &cfg));
    /* 既定の閾値（120/128 バイト）では 2 Mbaud で 40 µs しか余裕がなく、
     * FAT 処理中に次のフレームが届くと HW FIFO があふれる。早めに割り込ませる */
    ESP_ERROR_CHECK(uart_set_rx_full_threshold(LINK_UART_NUM, 32));
    ESP_ERROR_CHECK(uart_set_rx_timeout(LINK_UART_NUM, 4));
    esp_log_set_vprintf(log_vprintf);
    xTaskCreatePinnedToCore(rx_task, "link_rx", 16384, NULL, 7, NULL, 0); /* ROM の tdefl がスタックを多く使う */
    xTaskCreate(uart_evt_task, "link_evt", 3072, NULL, 5, NULL);
    return ESP_OK;
}
