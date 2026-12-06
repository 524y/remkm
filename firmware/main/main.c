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
#define FW_VERSION "0.11.0"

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

/* p[0..n) をファイル名として name（FS_NAME_MAX バイト）に写す。名前の途中に 0 があればそこまで。
 * 長すぎれば false（切り詰めると別のファイルを指してしまうため） */
#define FS_NAME_MAX 256
static bool copy_name(char *name, const uint8_t *p, size_t n)
{
    const uint8_t *z = memchr(p, 0, n);
    if (z) n = z - p;
    if (n >= FS_NAME_MAX) return false;
    memcpy(name, p, n);
    name[n] = 0;
    return true;
}

static void restart_task(void *arg)
{
    vTaskDelay(pdMS_TO_TICKS(100));
    esp_restart();
}

/* 応答のデータ（RESP の status の後）。処理関数は link_rx タスクから 1 つずつ呼ばれる */
static uint8_t s_buf[FRAME_MAX_PAYLOAD_RESP];

/* --- 入力系（応答なし） --- */

static void cmd_kbd(uint8_t seq, const uint8_t *p, size_t len) { usb_km_kbd(p[0], &p[1]); }

static void cmd_mouse_rel(uint8_t seq, const uint8_t *p, size_t len)
{
    int16_t dx, dy;
    memcpy(&dx, &p[1], 2);
    memcpy(&dy, &p[3], 2);
    usb_km_mouse_rel(p[0], dx, dy, (int8_t)p[5], (int8_t)p[6]);
}

static void cmd_mouse_abs(uint8_t seq, const uint8_t *p, size_t len)
{
    uint16_t x, y;
    memcpy(&x, &p[1], 2);
    memcpy(&y, &p[3], 2);
    usb_km_mouse_abs(p[0], x, y, (int8_t)p[5], (int8_t)p[6]);
}

static void cmd_consumer(uint8_t seq, const uint8_t *p, size_t len)
{
    uint16_t u1, u2;
    memcpy(&u1, p, 2);
    memcpy(&u2, &p[2], 2);
    usb_km_consumer(u1, u2);
}

static void cmd_system(uint8_t seq, const uint8_t *p, size_t len) { usb_km_system(p[0], p[1]); }

static void cmd_focus(uint8_t seq, const uint8_t *p, size_t len)
{
    status_led_focus(p[0] <= FOCUS_NONE ? (focus_t)p[0] : FOCUS_NONE);
}

/* --- 要求（RESP を返す） --- */

static void cmd_release_all(uint8_t seq, const uint8_t *p, size_t len)
{
    usb_km_release_all();
    link_resp(seq, ST_OK, NULL, 0);
}

/* v7: fw_ver に長さを付け、項目は後ろに足していく（docs/protocol.md の PING 応答） */
static void cmd_ping(uint8_t seq, const uint8_t *p, size_t len)
{
    uint32_t kib = storage_size_kib();
    size_t fl = strlen(FW_VERSION);
    s_buf[0] = PROTO_VERSION;
    s_buf[1] = usb_km_mounted();
    s_buf[2] = usb_km_leds();
    s_buf[3] = s_usb_mode;
    s_buf[4] = storage_owner();
    memcpy(&s_buf[5], &kib, 4);
    s_buf[9] = cdc_relay_dtr();
    s_buf[10] = fl;
    memcpy(&s_buf[11], FW_VERSION, fl);
    link_resp(seq, ST_OK, s_buf, 11 + fl);
}

static void cmd_msc_enable(uint8_t seq, const uint8_t *p, size_t len)
{
    if (p[0] >= USB_MODE_COUNT) {
        link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        return;
    }
    link_resp(seq, ST_OK, NULL, 0);
    if (p[0] != s_usb_mode) {
        nvs_set_usb_mode((usb_mode_t)p[0]);
        usb_km_release_all();
        xTaskCreate(restart_task, "restart", 2048, NULL, 1, NULL); /* 再起動で USB を再列挙 */
    }
}

static void cmd_media(uint8_t seq, const uint8_t *p, size_t len)
{
    if (!storage_enabled()) {
        link_resp(seq, ST_DISABLED, NULL, 0);
        return;
    }
    esp_err_t err = storage_set_owner(p[0] ? MEDIA_REMOTE : MEDIA_LOCAL);
    link_resp(seq, err == ESP_OK ? ST_OK : ST_ERR, NULL, 0);
}

static void cmd_cdc_write(uint8_t seq, const uint8_t *p, size_t len) { link_resp(seq, cdc_relay_write(p, len), NULL, 0); }

static void cmd_fs_list(uint8_t seq, const uint8_t *p, size_t len)
{
    uint16_t start = 0;
    size_t out = 0;
    if (len >= 2) memcpy(&start, p, 2);
    int st = storage_list(start, s_buf, sizeof(s_buf), &out);
    link_resp(seq, st, s_buf, out);
}

static void cmd_fs_utime(uint8_t seq, const uint8_t *p, size_t len) /* mtime:u32 name */
{
    uint32_t mt;
    char name[FS_NAME_MAX];
    memcpy(&mt, p, 4);
    if (!copy_name(name, &p[4], len - 4)) {
        link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        return;
    }
    link_resp(seq, storage_utime(name, mt), NULL, 0);
}

static void cmd_fs_read(uint8_t seq, const uint8_t *p, size_t len) /* offset:u32 maxlen:u16 name */
{
    uint32_t off;
    uint16_t maxlen;
    char name[FS_NAME_MAX];
    size_t out = 0;
    memcpy(&off, p, 4);
    memcpy(&maxlen, &p[4], 2);
    if (!copy_name(name, &p[6], len - 6)) {
        link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        return;
    }
    if (maxlen > sizeof(s_buf)) maxlen = sizeof(s_buf);
    int st = storage_read(name, off, s_buf, maxlen, &out);
    link_resp(seq, st, s_buf, out);
}

static void cmd_fs_write(uint8_t seq, const uint8_t *p, size_t len) /* offset:u32 name 0x00 data */
{
    uint32_t off;
    char name[FS_NAME_MAX];
    memcpy(&off, p, 4);
    const uint8_t *z = memchr(&p[4], 0, len - 4);
    if (!z || !copy_name(name, &p[4], z - &p[4])) {
        link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        return;
    }
    const uint8_t *data = z + 1;
    link_resp(seq, storage_write(name, off, data, len - (data - p)), NULL, 0);
}

static void cmd_fs_write_z(uint8_t seq, const uint8_t *p, size_t len) /* offset:u32 rawlen:u16 name 0x00 zdata */
{
    uint32_t off;
    uint16_t rawlen;
    char name[FS_NAME_MAX];
    memcpy(&off, p, 4);
    memcpy(&rawlen, &p[4], 2);
    const uint8_t *z = memchr(&p[6], 0, len - 6);
    if (!z || !copy_name(name, &p[6], z - &p[6])) {
        link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        return;
    }
    link_resp(seq, zfs_write(name, off, rawlen, z + 1, len - (z + 1 - p)), NULL, 0);
}

static void cmd_fs_read_z(uint8_t seq, const uint8_t *p, size_t len) /* offset:u32 rawlen:u16 name */
{
    uint32_t off;
    uint16_t rawlen;
    char name[FS_NAME_MAX];
    size_t out = 0;
    memcpy(&off, p, 4);
    memcpy(&rawlen, &p[4], 2);
    if (!copy_name(name, &p[6], len - 6)) {
        link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        return;
    }
    int st = zfs_read(name, off, rawlen, s_buf, sizeof(s_buf), &out);
    link_resp(seq, st, s_buf, out);
}

static void cmd_fs_delete(uint8_t seq, const uint8_t *p, size_t len)
{
    char name[FS_NAME_MAX];
    if (!copy_name(name, p, len)) {
        link_resp(seq, ST_BAD_REQUEST, NULL, 0);
        return;
    }
    link_resp(seq, storage_delete(name), NULL, 0);
}

static void cmd_fs_format(uint8_t seq, const uint8_t *p, size_t len) { link_resp(seq, storage_format(), NULL, 0); }

static void cmd_ble_pair(uint8_t seq, const uint8_t *p, size_t len) /* [host_addr:u8[6]]（表記順）→ passkey:u32 window_s:u8 */
{
    uint32_t pk;
    if (ble_link_pair_start(len >= 6 ? p : NULL, &pk) != ESP_OK) {
        link_resp(seq, ST_ERR, NULL, 0);
        return;
    }
    memcpy(s_buf, &pk, 4);
    s_buf[4] = BLE_PAIR_WINDOW_S;
    link_resp(seq, ST_OK, s_buf, 5);
}

static void cmd_ble_unpair(uint8_t seq, const uint8_t *p, size_t len)
{
    ble_link_unpair();
    link_resp(seq, ST_OK, NULL, 0);
}

static void cmd_ble_status(uint8_t seq, const uint8_t *p, size_t len)
{
    ble_link_status_t bs;
    ble_link_get_status(&bs);
    s_buf[0] = link_current_src();
    s_buf[1] = link_active();
    s_buf[2] = link_uart_active();
    s_buf[3] = bs.connected;
    s_buf[4] = bs.secure;
    s_buf[5] = bs.bonds;
    s_buf[6] = bs.pair_left_s;
    memcpy(&s_buf[7], &bs.mtu, 2);
    memcpy(&s_buf[9], &bs.conn_itvl, 2);
    s_buf[11] = bs.addr_type;
    memcpy(&s_buf[12], bs.addr, 6);
    link_resp(seq, ST_OK, s_buf, 18);
}

/* ホスト → デバイスのフレーム種別の表（docs/protocol.md）。種別を足すときはここに 1 行足す。
 * F_IN: 応答なし / F_ANY: UART 優先の間も BLE から受け付ける / F_UART: BLE からは DENIED / F_ACT: 届いた経路を入力の受付先にする */
#define F_IN LINK_CMD_INPUT
#define F_ANY LINK_CMD_ANY_LINK
#define F_UART LINK_CMD_UART_ONLY
#define F_ACT LINK_CMD_ACTIVATE
static const link_cmd_t CMDS[] = {
    /* type          flags          min_len 処理 */
    {T_KBD,          F_IN | F_ACT,  7, cmd_kbd},
    {T_MOUSE_REL,    F_IN | F_ACT,  7, cmd_mouse_rel},
    {T_MOUSE_ABS,    F_IN | F_ACT,  7, cmd_mouse_abs},
    {T_CONSUMER,     F_IN | F_ACT,  4, cmd_consumer},
    {T_SYSTEM,       F_IN | F_ACT,  2, cmd_system},
    {T_FOCUS,        F_IN | F_ACT,  1, cmd_focus},
    {T_RELEASE_ALL,  F_ACT,         0, cmd_release_all},
    {T_PING,         F_ANY,         0, cmd_ping},
    {T_MSC_ENABLE,   0,             1, cmd_msc_enable},
    {T_MEDIA,        0,             1, cmd_media},
    {T_FS_LIST,      0,             0, cmd_fs_list},
    {T_FS_READ,      0,             7, cmd_fs_read},
    {T_FS_WRITE,     0,             6, cmd_fs_write},
    {T_FS_DELETE,    0,             0, cmd_fs_delete},
    {T_FS_FORMAT,    0,             0, cmd_fs_format},
    {T_FS_UTIME,     0,             5, cmd_fs_utime},
    {T_FS_WRITE_Z,   0,             8, cmd_fs_write_z},
    {T_FS_READ_Z,    0,             7, cmd_fs_read_z},
    {T_BLE_PAIR,     F_UART,        0, cmd_ble_pair},
    {T_BLE_UNPAIR,   F_UART,        0, cmd_ble_unpair},
    {T_BLE_STATUS,   F_ANY,         0, cmd_ble_status},
    {T_CDC_WRITE,    0,             0, cmd_cdc_write},
};
#undef F_IN
#undef F_ANY
#undef F_UART
#undef F_ACT

void app_main(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        nvs_flash_init();
    }
    status_led_start();
    link_start(LINK_BAUD, CMDS, sizeof(CMDS) / sizeof(CMDS[0]));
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
