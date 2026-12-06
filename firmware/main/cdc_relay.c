/* CDC-ACM の中継。ESP32 は中身を解釈せず、バイト列をそのまま受け渡す（docs/protocol.md） */
#include "cdc_relay.h"

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "frame.h"
#include "link.h"
#include "proto.h"
#include "tinyusb.h"
#include "tinyusb_cdc_acm.h"
#include "class/cdc/cdc_device.h"
#include "device/usbd_pvt.h"

static const char *TAG = "cdc";

#define CDC_ITF 0
#define POLL_MS 100 /* DTR の変化はコールバックで知らせるが、USB の切断では呼ばれないので定期的にも見る */

static TaskHandle_t s_task;
static volatile bool s_enabled;
static SemaphoreHandle_t s_read_done;
static uint8_t s_rx_buf[FRAME_MAX_PAYLOAD];
static uint32_t s_rx_len;

bool cdc_relay_enabled(void) { return s_enabled; }

/* tud_cdc_n_connected: USB が構成済みで DTR=1。切断・バスリセットで line_state は 0 に戻る */
bool cdc_relay_dtr(void) { return s_enabled && tud_cdc_n_connected(CDC_ITF); }

static void rx_cb(int itf, cdcacm_event_t *event)
{
    xTaskNotifyGive(s_task);
}

static void line_state_cb(int itf, cdcacm_event_t *event)
{
    if (event->line_state_changed_data.dtr) {
        /* 開かれる前に残っていたものは捨てる（前の接続の残り・開く前に届いたもの） */
        tud_cdc_n_write_clear(CDC_ITF);
        tud_cdc_n_read_flush(CDC_ITF);
    }
    xTaskNotifyGive(s_task);
}

int cdc_relay_write(const uint8_t *data, size_t len)
{
    if (!s_enabled) {
        return ST_DISABLED;
    }
    if (!tud_cdc_n_connected(CDC_ITF)) {
        return ST_NOT_OPEN;
    }
    if (len == 0) {
        return ST_OK;
    }
    if (tud_cdc_n_write_available(CDC_ITF) < len) {
        tud_cdc_n_write_flush(CDC_ITF);
        return ST_BUSY;
    }
    tud_cdc_n_write(CDC_ITF, data, len);
    tud_cdc_n_write_flush(CDC_ITF);
    return ST_OK;
}

/* USB タスクで実行する。tud_cdc_n_read は FIFO から読んだあと次の受信（ep_buf への DMA）を始めるが、
 * USB タスクは転送完了時に「使用中」を解除してから ep_buf を FIFO へ写すので、別タスクから呼ぶと
 * その間に次の受信が始まり、写す前の 64 バイトが次のパケットで上書きされる（1 パケット消えて次が 2 回届く）。
 * USB タスクの中で呼べば転送完了の処理と順番に並ぶ */
static void read_in_usb_task(void *arg)
{
    s_rx_len = tud_cdc_n_read(CDC_ITF, s_rx_buf, sizeof(s_rx_buf));
    xSemaphoreGive(s_read_done);
}

static void relay_task(void *arg)
{
    bool sent_dtr = false;
    for (;;) {
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(POLL_MS));
        /* 状態を先に送る（開いた直後に書かれたデータより前に届くように） */
        bool dtr = tud_cdc_n_connected(CDC_ITF);
        if (dtr != sent_dtr) {
            sent_dtr = dtr;
            uint8_t p = dtr;
            ESP_LOGI(TAG, "dtr=%d", dtr);
            link_send(T_EVENT_CDC_STATE, 0, &p, 1);
        }
        /* 読んだ分だけ TinyUSB が次の受信を受け付ける。送り先が遅ければリモートには NAK で待ってもらう */
        while (tud_cdc_n_available(CDC_ITF)) {
            usbd_defer_func(read_in_usb_task, NULL, false);
            xSemaphoreTake(s_read_done, portMAX_DELAY);
            if (s_rx_len == 0) {
                break;
            }
            link_send(T_EVENT_CDC, 0, s_rx_buf, s_rx_len);
        }
    }
}

esp_err_t cdc_relay_start(void)
{
    s_read_done = xSemaphoreCreateBinary();
    xTaskCreate(relay_task, "cdc_relay", 4096, NULL, 5, &s_task);
    const tinyusb_config_cdcacm_t cfg = {
        .cdc_port = TINYUSB_CDC_ACM_0,
        .callback_rx = rx_cb,
        .callback_line_state_changed = line_state_cb,
    };
    esp_err_t err = tinyusb_cdcacm_init(&cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "tinyusb_cdcacm_init: %s", esp_err_to_name(err));
        return err;
    }
    s_enabled = true;
    return ESP_OK;
}
