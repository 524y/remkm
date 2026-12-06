#include <string.h>
#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "ble_link.h"
#include "cdc_relay.h"
#include "frame.h"
#include "link.h"
#include "proto.h"
#include "status_led.h"
#include "storage.h"
#include "usb_km.h"
#include "zfs.h"

static const char *TAG = "remkm";

#define LINK_BAUD 4000000
#define DISK_BYTES (4 * 1024 * 1024)
#define FW_VERSION "0.10.0"

static usb_mode_t s_usb_mode;

/* USB 構成（MSC_ENABLE の値）。キー名は v5 までの「ストレージ有効」と同じ */
static usb_mode_t nvs_get_usb_mode(void)
{
    nvs_handle_t h;
    uint8_t v = USB_MODE_KM_MSC; /* 既定: ストレージ有効・CDC なし */
    if (nvs_open("remkm", NVS_READONLY, &h) == ESP_OK) {
        nvs_get_u8(h, "msc", &v);
        nvs_close(h);
    }
    return v < USB_MODE_COUNT ? (usb_mode_t)v : USB_MODE_KM_MSC;
}

static void nvs_set_usb_mode(usb_mode_t mode)
{
    nvs_handle_t h;
    if (nvs_open("remkm", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_u8(h, "msc", mode);
        nvs_commit(h);
        nvs_close(h);
    }
}

static void on_led(uint8_t leds) { link_send(T_EVENT_LED, 0, &leds, 1); }

static void on_usb_state(bool mounted, bool suspended)
{
    uint8_t p[2] = {mounted, suspended};
    status_led_usb(mounted, suspended);
    link_send(T_EVENT_USB, 0, p, 2);
}

static void on_owner(media_owner_t owner)
{
    uint8_t p = owner;
    link_send(T_EVENT_MEDIA, 0, &p, 1);
}

static void restart_task(void *arg)
{
    vTaskDelay(pdMS_TO_TICKS(100));
    esp_restart();
}

static void handle(uint8_t type, uint8_t seq, const uint8_t *p, size_t len)
{
    usb_km_touch();
    status_led_host_seen();
    static uint8_t buf[FRAME_MAX_PAYLOAD_RESP];
    size_t out = 0;
    int st;

    switch (type) {
    case T_KBD:
        if (len >= 7) usb_km_kbd(p[0], &p[1]);
        return;
    case T_MOUSE_REL:
        if (len >= 7) {
            int16_t dx, dy;
            memcpy(&dx, &p[1], 2);
            memcpy(&dy, &p[3], 2);
            usb_km_mouse_rel(p[0], dx, dy, (int8_t)p[5], (int8_t)p[6]);
        }
        return;
    case T_MOUSE_ABS:
        if (len >= 7) {
            uint16_t x, y;
            memcpy(&x, &p[1], 2);
            memcpy(&y, &p[3], 2);
            usb_km_mouse_abs(p[0], x, y, (int8_t)p[5], (int8_t)p[6]);
        }
        return;
    case T_CONSUMER:
        if (len >= 4) {
            uint16_t u1, u2;
            memcpy(&u1, p, 2);
            memcpy(&u2, &p[2], 2);
            usb_km_consumer(u1, u2);
        }
        return;
    case T_SYSTEM:
        if (len >= 2) usb_km_system(p[0], p[1]);
        return;
    case T_FOCUS:
        if (len >= 1) status_led_focus(p[0] <= FOCUS_NONE ? (focus_t)p[0] : FOCUS_NONE);
        return;
    case T_RELEASE_ALL:
        usb_km_release_all();
        link_resp(seq, ST_OK, NULL, 0);
        return;
    case T_PING: {
        uint32_t kib = storage_size_kib();
        buf[0] = PROTO_VERSION;
        buf[1] = usb_km_mounted();
        buf[2] = usb_km_leds();
        buf[3] = s_usb_mode;
        buf[4] = storage_owner();
        memcpy(&buf[5], &kib, 4);
        buf[9] = cdc_relay_dtr();
        memcpy(&buf[10], FW_VERSION, strlen(FW_VERSION));
        link_resp(seq, ST_OK, buf, 10 + strlen(FW_VERSION));
        return;
    }
    case T_MSC_ENABLE:
        if (len < 1 || p[0] >= USB_MODE_COUNT) break;
        if (p[0] != s_usb_mode) {
            nvs_set_usb_mode((usb_mode_t)p[0]);
            link_resp(seq, ST_OK, NULL, 0);
            usb_km_release_all();
            xTaskCreate(restart_task, "restart", 2048, NULL, 1, NULL); /* 再起動で USB を再列挙 */
        } else {
            link_resp(seq, ST_OK, NULL, 0);
        }
        return;
    case T_MEDIA:
        if (len < 1) break;
        if (!storage_enabled()) {
            link_resp(seq, ST_DISABLED, NULL, 0);
        } else {
            esp_err_t err = storage_set_owner(p[0] ? MEDIA_REMOTE : MEDIA_LOCAL);
            link_resp(seq, err == ESP_OK ? ST_OK : ST_ERR, NULL, 0);
        }
        return;
    case T_CDC_WRITE:
        link_resp(seq, cdc_relay_write(p, len), NULL, 0);
        return;
    case T_FS_LIST: {
        uint16_t start = 0;
        if (len >= 2) memcpy(&start, p, 2);
        st = storage_list(start, buf, FRAME_MAX_PAYLOAD_RESP, &out);
        link_resp(seq, st, buf, out);
        return;
    }
    case T_FS_UTIME: {
        if (len < 5) break;
        uint32_t mt;
        memcpy(&mt, p, 4);
        char name[256];
        size_t nl = len - 4 < sizeof(name) - 1 ? len - 4 : sizeof(name) - 1;
        memcpy(name, &p[4], nl);
        name[nl] = 0;
        link_resp(seq, storage_utime(name, mt), NULL, 0);
        return;
    }
    case T_FS_READ: {
        if (len < 7) break;
        uint32_t off;
        uint16_t maxlen;
        memcpy(&off, p, 4);
        memcpy(&maxlen, &p[4], 2);
        char name[256];
        size_t nl = len - 6 < sizeof(name) - 1 ? len - 6 : sizeof(name) - 1;
        memcpy(name, &p[6], nl);
        name[nl] = 0;
        if (maxlen > sizeof(buf)) maxlen = sizeof(buf);
        st = storage_read(name, off, buf, maxlen, &out);
        link_resp(seq, st, buf, out);
        return;
    }
    case T_FS_WRITE: {
        if (len < 6) break;
        uint32_t off;
        memcpy(&off, p, 4);
        const uint8_t *z = memchr(&p[4], 0, len - 4);
        if (!z) break;
        char name[256];
        size_t nl = z - &p[4];
        if (nl >= sizeof(name)) break;
        memcpy(name, &p[4], nl);
        name[nl] = 0;
        const uint8_t *data = z + 1;
        st = storage_write(name, off, data, len - (data - p));
        link_resp(seq, st, NULL, 0);
        return;
    }
    case T_FS_WRITE_Z: { /* offset:u32 rawlen:u16 name 0x00 zdata */
        if (len < 8) break;
        uint32_t off;
        uint16_t rawlen;
        memcpy(&off, p, 4);
        memcpy(&rawlen, &p[4], 2);
        const uint8_t *z = memchr(&p[6], 0, len - 6);
        if (!z) break;
        char name[256];
        size_t nl = z - &p[6];
        if (nl >= sizeof(name)) break;
        memcpy(name, &p[6], nl);
        name[nl] = 0;
        st = zfs_write(name, off, rawlen, z + 1, len - (z + 1 - p));
        link_resp(seq, st, NULL, 0);
        return;
    }
    case T_FS_READ_Z: { /* offset:u32 rawlen:u16 name */
        if (len < 7) break;
        uint32_t off;
        uint16_t rawlen;
        memcpy(&off, p, 4);
        memcpy(&rawlen, &p[4], 2);
        char name[256];
        size_t nl = len - 6 < sizeof(name) - 1 ? len - 6 : sizeof(name) - 1;
        memcpy(name, &p[6], nl);
        name[nl] = 0;
        st = zfs_read(name, off, rawlen, buf, sizeof(buf), &out);
        link_resp(seq, st, buf, out);
        return;
    }
    case T_FS_DELETE: {
        char name[256];
        size_t nl = len < sizeof(name) - 1 ? len : sizeof(name) - 1;
        memcpy(name, p, nl);
        name[nl] = 0;
        link_resp(seq, storage_delete(name), NULL, 0);
        return;
    }
    case T_FS_FORMAT:
        link_resp(seq, storage_format(), NULL, 0);
        return;
    case T_BLE_PAIR: { /* [host_addr:u8[6]]（表記順）→ passkey:u32 window_s:u8 */
        if (link_current_src() != LINK_UART) { /* ペアリングは有線でつないだ手元 PC からだけ */
            link_resp(seq, ST_DENIED, NULL, 0);
            return;
        }
        uint32_t pk;
        if (ble_link_pair_start(len >= 6 ? p : NULL, &pk) != ESP_OK) {
            link_resp(seq, ST_ERR, NULL, 0);
            return;
        }
        memcpy(buf, &pk, 4);
        buf[4] = BLE_PAIR_WINDOW_S;
        link_resp(seq, ST_OK, buf, 5);
        return;
    }
    case T_BLE_UNPAIR:
        if (link_current_src() != LINK_UART) {
            link_resp(seq, ST_DENIED, NULL, 0);
            return;
        }
        ble_link_unpair();
        link_resp(seq, ST_OK, NULL, 0);
        return;
    case T_BLE_STATUS: {
        ble_link_status_t bs;
        ble_link_get_status(&bs);
        buf[0] = link_current_src();
        buf[1] = link_active();
        buf[2] = link_uart_active();
        buf[3] = bs.connected;
        buf[4] = bs.secure;
        buf[5] = bs.bonds;
        buf[6] = bs.pair_left_s;
        memcpy(&buf[7], &bs.mtu, 2);
        memcpy(&buf[9], &bs.conn_itvl, 2);
        buf[11] = bs.addr_type;
        memcpy(&buf[12], bs.addr, 6);
        link_resp(seq, ST_OK, buf, 18);
        return;
    }
    default:
        break;
    }
    link_resp(seq, ST_BAD_REQUEST, NULL, 0);
}

void app_main(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        nvs_flash_init();
    }
    status_led_start();
    link_start(LINK_BAUD, handle);
    ESP_LOGI(TAG, "remkm firmware " FW_VERSION);

    s_usb_mode = nvs_get_usb_mode();
    if (s_usb_mode != USB_MODE_KM && storage_init(DISK_BYTES, on_owner) != ESP_OK) {
        ESP_LOGE(TAG, "storage init failed; continuing without MSC and CDC");
        s_usb_mode = USB_MODE_KM; /* CDC だけの構成は作らない（スクリプトの置き場所がない） */
    }
    if (usb_km_start(s_usb_mode, on_led, on_usb_state) == ESP_OK && s_usb_mode == USB_MODE_KM_MSC_CDC) {
        cdc_relay_start();
    }
    if (ble_link_start() != ESP_OK) {
        ESP_LOGE(TAG, "ble init failed; UART only");
    }
}
