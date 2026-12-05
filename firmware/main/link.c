/* UART0（CH343 経由でローカル PC）とのフレーム通信。docs/protocol.md 参照 */
#include "link.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include "driver/uart.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "frame.h"
#include "proto.h"
#include "status_led.h"

#define LINK_UART UART_NUM_0

static const char *TAG = "link";
static SemaphoreHandle_t s_tx_lock;
static QueueHandle_t s_uart_q;
static link_handler_t s_handler;
static uint8_t s_tx_body[FRAME_MAX_BODY];
static uint8_t s_tx_enc[FRAME_MAX_ENCODED + 2];

void link_send(uint8_t type, uint8_t seq, const uint8_t *payload, size_t len)
{
    if (len > FRAME_MAX_PAYLOAD || !s_tx_lock) {
        return;
    }
    xSemaphoreTake(s_tx_lock, portMAX_DELAY);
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
    uart_write_bytes(LINK_UART, s_tx_enc, n + 2);
    xSemaphoreGive(s_tx_lock);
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
    link_send(T_RESP, seq, buf, len + 1);
    xSemaphoreGive(lock);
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
        link_send(T_LOG, 0, (const uint8_t *)buf, len);
    }
    return n;
}

static void rx_task(void *arg)
{
    static uint8_t raw[FRAME_MAX_ENCODED + 16];
    static uint8_t body[FRAME_MAX_BODY];
    uint8_t chunk[256];
    size_t rlen = 0;
    bool overflow = false;
    for (;;) {
        /* 1 バイト届くまで待ち、その後は届いている分だけ読む（まとめ待ちしない） */
        int n = uart_read_bytes(LINK_UART, chunk, 1, portMAX_DELAY);
        if (n == 1) {
            size_t avail = 0;
            uart_get_buffered_data_len(LINK_UART, &avail);
            if (avail > sizeof(chunk) - 1) avail = sizeof(chunk) - 1;
            if (avail) {
                int m = uart_read_bytes(LINK_UART, chunk + 1, avail, 0);
                if (m > 0) n += m;
            }
        }
        for (int i = 0; i < n; i++) {
            uint8_t c = chunk[i];
            if (c != 0) {
                if (rlen < sizeof(raw)) {
                    raw[rlen++] = c;
                } else {
                    overflow = true;
                }
                continue;
            }
            if (rlen && overflow) {
                ESP_LOGW(TAG, "frame too long (%u)", (unsigned)rlen);
                status_led_error();
            } else if (rlen) {
                int bl = cobs_decode(raw, rlen, body, sizeof(body));
                if (bl >= 4) {
                    uint16_t crc = body[bl - 2] | (body[bl - 1] << 8);
                    if (crc16_ccitt(body, bl - 2) == crc) {
                        s_handler(body[0], body[1], &body[2], bl - 4);
                    } else {
                        ESP_LOGW(TAG, "crc mismatch (len %d)", bl);
                        status_led_error();
                    }
                } else {
                    ESP_LOGW(TAG, "bad cobs (raw %u)", (unsigned)rlen);
                    status_led_error();
                }
            }
            rlen = 0;
            overflow = false;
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

esp_err_t link_start(int baud, link_handler_t handler)
{
    s_handler = handler;
    s_tx_lock = xSemaphoreCreateMutex();
    uart_config_t cfg = {
        .baud_rate = baud,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_driver_install(LINK_UART, 8192, 8192, 16, &s_uart_q, 0));
    ESP_ERROR_CHECK(uart_param_config(LINK_UART, &cfg));
    /* 既定の閾値（120/128 バイト）では 2 Mbaud で 40 µs しか余裕がなく、
     * FAT 処理中に次のフレームが届くと HW FIFO があふれる。早めに割り込ませる */
    ESP_ERROR_CHECK(uart_set_rx_full_threshold(LINK_UART, 32));
    ESP_ERROR_CHECK(uart_set_rx_timeout(LINK_UART, 4));
    esp_log_set_vprintf(log_vprintf);
    xTaskCreatePinnedToCore(rx_task, "link_rx", 16384, NULL, 7, NULL, 0); /* ROM の tdefl がスタックを多く使う */
    xTaskCreate(uart_evt_task, "link_evt", 3072, NULL, 5, NULL);
    return ESP_OK;
}
