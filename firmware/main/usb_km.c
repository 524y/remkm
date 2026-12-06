/* USB 複合デバイス: HID キーボード(Boot) / HID 相対マウス / HID 絶対ポインタ / MSC(任意) / CDC-ACM(任意)
 * ESP32-S3 の IN エンドポイントは EP0 を含めて 5 個まで（GHWCFG4.INEps=4 を実機で確認。TinyUSB の設定値 5 は EP0 を除いた数で 1 つ多い）。
 * CDC 付き（4A12）は CDC が IN を 2 個使うので、HID を 1 つのインターフェース（Boot キーボード＋Report ID）にまとめる。 */
#include "usb_km.h"

#include <string.h>
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_private/usb_phy.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "tinyusb.h"
#include "class/hid/hid_device.h"

static const char *TAG = "usb_km";

#define REMKM_VID 0x303A
#define PID_KM 0x4A10
#define PID_KM_MSC 0x4A11
#define PID_KM_MSC_CDC 0x4A12
#define KEEPALIVE_TIMEOUT_US (1000 * 1000)

enum { ITF_KBD = 0, ITF_MOUSE, ITF_ABS, ITF_MSC, ITF_TOTAL_MSC };
/* CDC 付き: HID は 1 インターフェース（HID インスタンス 0 = HID_KBD）にまとめる */
enum { ITF3_HID = 0, ITF3_MSC, ITF3_CDC, ITF3_CDC_DATA, ITF3_TOTAL };
enum { HID_KBD = 0, HID_MOUSE = 1, HID_ABS = 2 };

#define EP_KBD 0x81
#define EP_MOUSE 0x82
#define EP_ABS 0x83
#define EP_MSC_OUT 0x04
#define EP_MSC_IN 0x84
/* CDC 付きの構成（IN は 0x81..0x84 の 4 個） */
#define EP3_HID 0x81
#define EP3_MSC_OUT 0x02
#define EP3_MSC_IN 0x82
#define EP3_CDC_NOTIF 0x83
#define EP3_CDC_OUT 0x04
#define EP3_CDC_IN 0x84

/* ---- report descriptors ---------------------------------------------- */
static const uint8_t desc_kbd[] = {TUD_HID_REPORT_DESC_KEYBOARD()};

#define RID_MOUSE 1
#define RID_CONSUMER 2
#define RID_SYSTEM 3
#define RID_ABS 4 /* 以下は CDC 付きの構成でだけ使う */
#define RID_KBD 5

/* 相対マウス (Report ID 1): buttons(5bit) X,Y(int16) wheel(int8) AC pan(int8)
 * Consumer Control (Report ID 2): usage(u16) x2  音量・再生・明るさ等 */
#define DESC_MOUSE_BODY \
    0x05, 0x01, 0x09, 0x02, 0xA1, 0x01,             /* Usage Page GD, Usage Mouse, Collection App */ \
    0x85, RID_MOUSE,                                /*   Report ID */ \
    0x09, 0x01, 0xA1, 0x00,                         /*   Usage Pointer, Collection Physical */ \
    0x05, 0x09, 0x19, 0x01, 0x29, 0x05,             /*     Buttons 1..5 */ \
    0x15, 0x00, 0x25, 0x01, 0x95, 0x05, 0x75, 0x01, 0x81, 0x02, \
    0x95, 0x01, 0x75, 0x03, 0x81, 0x03,             /*     padding */ \
    0x05, 0x01, 0x09, 0x30, 0x09, 0x31,             /*     X, Y */ \
    0x16, 0x01, 0x80, 0x26, 0xFF, 0x7F, 0x75, 0x10, 0x95, 0x02, 0x81, 0x06, \
    0x09, 0x38,                                     /*     Wheel */ \
    0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06, \
    0x05, 0x0C, 0x0A, 0x38, 0x02,                   /*     AC Pan */ \
    0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06, \
    0xC0, 0xC0, \
    0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01,             /* Usage Page Consumer, Usage Consumer Control, Collection App */ \
    0x85, RID_CONSUMER, \
    0x15, 0x00, 0x26, 0xFF, 0x03, 0x19, 0x00, 0x2A, 0xFF, 0x03, /* Logical/Usage 0..0x3FF */ \
    0x75, 0x10, 0x95, 0x02, 0x81, 0x00,             /* 2 x 16bit, Input (Data, Array) */ \
    0xC0, \
    /* System Control (Report ID 3): Generic Desktop の usage を直接値として送る（2 個まで） \
     * 例: 0xA9 System Microphone Mute, 0xB5 System Display Toggle Int/Ext */ \
    0x05, 0x01, 0x09, 0x80, 0xA1, 0x01,             /* Usage Page GD, Usage System Control, Collection App */ \
    0x85, RID_SYSTEM, \
    0x15, 0xA0, 0x26, 0xB7, 0x00, 0x19, 0xA0, 0x29, 0xB7, /* Logical/Usage 0xA0..0xB7（電源・スリープ 0x81-0x83 は含めない） */ \
    0x75, 0x08, 0x95, 0x02, 0x81, 0x00,             /* 2 x 8bit, Input (Data, Array) */ \
    0xC0

static const uint8_t desc_mouse[] = {DESC_MOUSE_BODY};

/* 絶対ポインタの中身（Physical コレクション）: buttons(5bit) X,Y(0..32767) wheel pan */
#define DESC_ABS_BODY \
    0x09, 0x01, 0xA1, 0x00, \
    0x05, 0x09, 0x19, 0x01, 0x29, 0x05, \
    0x15, 0x00, 0x25, 0x01, 0x95, 0x05, 0x75, 0x01, 0x81, 0x02, \
    0x95, 0x01, 0x75, 0x03, 0x81, 0x03, \
    0x05, 0x01, 0x09, 0x30, 0x09, 0x31, \
    0x15, 0x00, 0x26, 0xFF, 0x7F, 0x35, 0x00, 0x46, 0xFF, 0x7F, 0x75, 0x10, 0x95, 0x02, 0x81, 0x02, \
    0x09, 0x38, \
    0x15, 0x81, 0x25, 0x7F, 0x35, 0x00, 0x45, 0x00, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06, \
    0x05, 0x0C, 0x0A, 0x38, 0x02, \
    0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06, \
    0xC0

/* 絶対ポインタ（独立したインターフェース、Report ID なし） */
static const uint8_t desc_abs[] = {
    0x05, 0x01, 0x09, 0x02, 0xA1, 0x01,
    DESC_ABS_BODY,
    0xC0,
};

/* CDC 付きの構成: キーボード（Report ID 5）＋ desc_mouse の中身 ＋ 絶対ポインタ（Report ID 4）を 1 つに。
 * 絶対ポインタのアプリケーションコレクションは Mouse ではなく Pointer にして、OS が相対マウスとは別の入力デバイスとして扱うようにする。
 * ホスト（BIOS 等）がブートプロトコルにしたときは Report ID なしのキーボードだけを送る */
static const uint8_t desc_combo[] = {
    TUD_HID_REPORT_DESC_KEYBOARD(HID_REPORT_ID(RID_KBD)),
    DESC_MOUSE_BODY,
    0x05, 0x01, 0x09, 0x01, 0xA1, 0x01,             /* Usage Page GD, Usage Pointer, Collection App */
    0x85, RID_ABS,
    DESC_ABS_BODY,
    0xC0,
};

typedef struct __attribute__((packed)) {
    uint8_t buttons;
    int16_t x, y;
    int8_t wheel, pan;
} mouse_report_t;

typedef struct __attribute__((packed)) {
    uint8_t buttons;
    uint16_t x, y;
    int8_t wheel, pan;
} abs_report_t;

/* ---- device / config / string descriptors ---------------------------- */
static tusb_desc_device_t s_dev_desc = {
    .bLength = sizeof(tusb_desc_device_t),
    .bDescriptorType = TUSB_DESC_DEVICE,
    .bcdUSB = 0x0200,
    .bDeviceClass = 0x00,
    .bDeviceSubClass = 0x00,
    .bDeviceProtocol = 0x00,
    .bMaxPacketSize0 = CFG_TUD_ENDPOINT0_SIZE,
    .idVendor = REMKM_VID,
    .idProduct = PID_KM,
    .bcdDevice = 0x0100,
    .iManufacturer = 1,
    .iProduct = 2,
    .iSerialNumber = 3,
    .bNumConfigurations = 1,
};

#define CFG_LEN_KM (TUD_CONFIG_DESC_LEN + 3 * TUD_HID_DESC_LEN)
#define CFG_LEN_KM_MSC (CFG_LEN_KM + TUD_MSC_DESC_LEN)

static const uint8_t s_cfg_km[] = {
    TUD_CONFIG_DESCRIPTOR(1, 3, 0, CFG_LEN_KM, TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),
    TUD_HID_DESCRIPTOR(ITF_KBD, 4, HID_ITF_PROTOCOL_KEYBOARD, sizeof(desc_kbd), EP_KBD, 8, 1),
    TUD_HID_DESCRIPTOR(ITF_MOUSE, 5, HID_ITF_PROTOCOL_NONE, sizeof(desc_mouse), EP_MOUSE, 16, 1),
    TUD_HID_DESCRIPTOR(ITF_ABS, 6, HID_ITF_PROTOCOL_NONE, sizeof(desc_abs), EP_ABS, 16, 1),
};

static const uint8_t s_cfg_km_msc[] = {
    TUD_CONFIG_DESCRIPTOR(1, 4, 0, CFG_LEN_KM_MSC, TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),
    TUD_HID_DESCRIPTOR(ITF_KBD, 4, HID_ITF_PROTOCOL_KEYBOARD, sizeof(desc_kbd), EP_KBD, 8, 1),
    TUD_HID_DESCRIPTOR(ITF_MOUSE, 5, HID_ITF_PROTOCOL_NONE, sizeof(desc_mouse), EP_MOUSE, 16, 1),
    TUD_HID_DESCRIPTOR(ITF_ABS, 6, HID_ITF_PROTOCOL_NONE, sizeof(desc_abs), EP_ABS, 16, 1),
    TUD_MSC_DESCRIPTOR(ITF_MSC, 7, EP_MSC_OUT, EP_MSC_IN, 64),
};

#define CFG_LEN_KM_MSC_CDC (TUD_CONFIG_DESC_LEN + TUD_HID_DESC_LEN + TUD_MSC_DESC_LEN + TUD_CDC_DESC_LEN)

static const uint8_t s_cfg_km_msc_cdc[] = {
    TUD_CONFIG_DESCRIPTOR(1, ITF3_TOTAL, 0, CFG_LEN_KM_MSC_CDC, TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),
    TUD_HID_DESCRIPTOR(ITF3_HID, 4, HID_ITF_PROTOCOL_KEYBOARD, sizeof(desc_combo), EP3_HID, 16, 1),
    TUD_MSC_DESCRIPTOR(ITF3_MSC, 7, EP3_MSC_OUT, EP3_MSC_IN, 64),
    TUD_CDC_DESCRIPTOR(ITF3_CDC, 6, EP3_CDC_NOTIF, 8, EP3_CDC_OUT, EP3_CDC_IN, 64),
};

static char s_serial[16];
static const char *s_strings[] = {
    (const char[]){0x09, 0x04},  /* 0: English */
    "remkm",                     /* 1: Manufacturer */
    "remkm KM",                  /* 2: Product */
    s_serial,                    /* 3: Serial */
    "remkm Keyboard",            /* 4 */
    "remkm Mouse",               /* 5 */
    "remkm Absolute Pointer",    /* 6（CDC 付きの構成では "remkm Serial"） */
    "remkm Storage",             /* 7 */
};  /* esp_tinyusb の上限は 8 個 */
static bool s_combo; /* HID を 1 インターフェースにまとめた構成（CDC 付き） */
static volatile usb_mode_t s_mode = USB_MODE_NONE;
static usb_phy_handle_t s_phy;
/* km_task が TinyUSB を呼ぶ間と、USB を止める・始める間を排他にする（作り直しの途中で tud_hid_* を呼ばない） */
static SemaphoreHandle_t s_usb_lock;

/* ---- state ------------------------------------------------------------ */
static portMUX_TYPE s_mux = portMUX_INITIALIZER_UNLOCKED;
static uint8_t s_kbd[8];
static QueueHandle_t s_kbd_q;   /* キーボード状態の変化を 1 つも落とさず順に送る */
static QueueHandle_t s_mouse_q; /* ボタン変化時点の相対マウスレポート */
static QueueHandle_t s_cons_q;  /* Consumer Control 状態の変化 */
static uint16_t s_cons[2];
static QueueHandle_t s_sys_q;   /* System Control 状態の変化 */
static uint8_t s_sys[2];
static uint8_t s_btn;
static int32_t s_dx, s_dy, s_wheel, s_pan;
static bool s_mouse_dirty;
static abs_report_t s_abs;
static bool s_abs_dirty;
static volatile int64_t s_last_touch;
static volatile uint8_t s_leds;
static volatile bool s_mounted, s_suspended;
static usb_led_cb_t s_led_cb;
static usb_state_cb_t s_state_cb;

static int32_t take_clamped(int32_t *acc, int32_t lim);

static bool any_pressed(void)
{
    if (s_btn || s_abs.buttons || s_kbd[0] || s_cons[0] || s_cons[1] || s_sys[0] || s_sys[1]) {
        return true;
    }
    for (int i = 2; i < 8; i++) {
        if (s_kbd[i]) return true;
    }
    return false;
}

static void wake_if_needed(void)
{
    if (s_suspended && s_mode != USB_MODE_NONE && tud_suspended()) {
        tud_remote_wakeup();
    }
}

void usb_km_touch(void) { s_last_touch = esp_timer_get_time(); }
bool usb_km_mounted(void) { return s_mounted; }
uint8_t usb_km_leds(void) { return s_leds; }
usb_mode_t usb_km_mode(void) { return s_mode; }

void usb_km_kbd(uint8_t mods, const uint8_t keys[6])
{
    taskENTER_CRITICAL(&s_mux);
    bool changed = s_kbd[0] != mods || memcmp(&s_kbd[2], keys, 6) != 0;
    s_kbd[0] = mods;
    s_kbd[1] = 0;
    memcpy(&s_kbd[2], keys, 6);
    uint8_t r[8];
    memcpy(r, s_kbd, 8);
    taskEXIT_CRITICAL(&s_mux);
    if (changed && xQueueSend(s_kbd_q, r, 0) != pdTRUE) {
        ESP_LOGW(TAG, "kbd queue full");
    }
    wake_if_needed();
}

void usb_km_mouse_rel(uint8_t buttons, int16_t dx, int16_t dy, int8_t wheel, int8_t pan)
{
    taskENTER_CRITICAL(&s_mux);
    if (buttons != s_btn) {
        /* ボタン変化: それまでの移動量を旧ボタン状態で確定させ、新ボタン状態をキューへ */
        mouse_report_t r = {.buttons = s_btn};
        r.x = (int16_t)take_clamped(&s_dx, 32767);
        r.y = (int16_t)take_clamped(&s_dy, 32767);
        r.wheel = (int8_t)take_clamped(&s_wheel, 127);
        r.pan = (int8_t)take_clamped(&s_pan, 127);
        mouse_report_t b = {.buttons = buttons};
        taskEXIT_CRITICAL(&s_mux);
        if (r.x || r.y || r.wheel || r.pan) xQueueSend(s_mouse_q, &r, 0);
        xQueueSend(s_mouse_q, &b, 0);
        taskENTER_CRITICAL(&s_mux);
    }
    s_btn = buttons;
    s_dx += dx;
    s_dy += dy;
    s_wheel += wheel;
    s_pan += pan;
    s_mouse_dirty = true;
    taskEXIT_CRITICAL(&s_mux);
    if (buttons) wake_if_needed();
}

void usb_km_mouse_abs(uint8_t buttons, uint16_t x, uint16_t y, int8_t wheel, int8_t pan)
{
    taskENTER_CRITICAL(&s_mux);
    s_abs.buttons = buttons;
    s_abs.x = x > 32767 ? 32767 : x;
    s_abs.y = y > 32767 ? 32767 : y;
    s_abs.wheel += wheel;  /* 送信時にクリア */
    s_abs.pan += pan;
    s_abs_dirty = true;
    taskEXIT_CRITICAL(&s_mux);
    if (buttons) wake_if_needed();
}

void usb_km_consumer(uint16_t u1, uint16_t u2)
{
    taskENTER_CRITICAL(&s_mux);
    bool changed = s_cons[0] != u1 || s_cons[1] != u2;
    s_cons[0] = u1;
    s_cons[1] = u2;
    taskEXIT_CRITICAL(&s_mux);
    if (changed) {
        uint16_t r[2] = {u1, u2};
        xQueueSend(s_cons_q, r, 0);
        if (u1 || u2) wake_if_needed();
    }
}

void usb_km_system(uint8_t u1, uint8_t u2)
{
    /* 0xA0..0xB7 以外（電源・スリープ等）は送らない */
    if (u1 && (u1 < 0xA0 || u1 > 0xB7)) u1 = 0;
    if (u2 && (u2 < 0xA0 || u2 > 0xB7)) u2 = 0;
    taskENTER_CRITICAL(&s_mux);
    bool changed = s_sys[0] != u1 || s_sys[1] != u2;
    s_sys[0] = u1;
    s_sys[1] = u2;
    taskEXIT_CRITICAL(&s_mux);
    if (changed) {
        uint8_t r[2] = {u1, u2};
        xQueueSend(s_sys_q, r, 0);
    }
}

void usb_km_release_all(void)
{
    /* link_rx・HID 送信タスク・USB のイベントから呼ばれる。s_cons / s_sys も usb_km_consumer / usb_km_system と
     * 同じクリティカルセクションの中で読んで消す（外で書くと、押下の直後に消して解放を送らず押されたままになりうる） */
    taskENTER_CRITICAL(&s_mux);
    memset(s_kbd, 0, sizeof(s_kbd));
    s_btn = 0;
    s_dx = s_dy = s_wheel = s_pan = 0;
    s_mouse_dirty = true;
    s_abs.buttons = 0;
    s_abs.wheel = s_abs.pan = 0;
    s_abs_dirty = true;
    bool cons = s_cons[0] || s_cons[1];
    bool sys = s_sys[0] || s_sys[1];
    s_cons[0] = s_cons[1] = 0;
    s_sys[0] = s_sys[1] = 0;
    taskEXIT_CRITICAL(&s_mux);
    if (s_kbd_q) {
        uint8_t zero[8] = {0};
        uint16_t czero[2] = {0, 0};
        xQueueReset(s_kbd_q);
        xQueueReset(s_mouse_q);
        xQueueReset(s_cons_q);
        xQueueReset(s_sys_q);
        xQueueSend(s_kbd_q, zero, 0);
        if (cons) xQueueSend(s_cons_q, czero, 0);
        if (sys) xQueueSend(s_sys_q, zero, 0);
    }
}

static int32_t take_clamped(int32_t *acc, int32_t lim)
{
    int32_t v = *acc;
    if (v > lim) v = lim;
    if (v < -lim) v = -lim;
    *acc -= v;
    return v;
}

/* km_task から s_usb_lock を持って呼ぶ */
static void send_reports(void)
{
    /* まとめた構成では全レポートが 1 つのエンドポイントを使う（1 ms に 1 つ、キーボード優先） */
    const uint8_t mouse_inst = s_combo ? HID_KBD : HID_MOUSE;
    const uint8_t abs_inst = s_combo ? HID_KBD : HID_ABS;
    const bool boot = s_combo && tud_hid_n_get_protocol(HID_KBD) == HID_PROTOCOL_BOOT;
    uint8_t kr[8];
    if (tud_hid_n_ready(HID_KBD) && xQueueReceive(s_kbd_q, kr, 0) == pdTRUE) {
        tud_hid_n_report(HID_KBD, s_combo && !boot ? RID_KBD : 0, kr, sizeof(kr));
    }
    if (boot) { /* ブートプロトコル中はキーボード以外を送れない。溜めずに捨てる */
        xQueueReset(s_mouse_q);
        xQueueReset(s_cons_q);
        xQueueReset(s_sys_q);
        taskENTER_CRITICAL(&s_mux);
        s_dx = s_dy = s_wheel = s_pan = 0;
        s_mouse_dirty = s_abs_dirty = false;
        taskEXIT_CRITICAL(&s_mux);
        return;
    }
    mouse_report_t mr;
    uint16_t cr[2];
    uint8_t sr[2];
    if (tud_hid_n_ready(mouse_inst) && xQueueReceive(s_cons_q, cr, 0) == pdTRUE) {
        tud_hid_n_report(mouse_inst, RID_CONSUMER, cr, sizeof(cr));
    } else if (tud_hid_n_ready(mouse_inst) && xQueueReceive(s_sys_q, sr, 0) == pdTRUE) {
        tud_hid_n_report(mouse_inst, RID_SYSTEM, sr, sizeof(sr));
    } else if (tud_hid_n_ready(mouse_inst) && xQueueReceive(s_mouse_q, &mr, 0) == pdTRUE) {
        tud_hid_n_report(mouse_inst, RID_MOUSE, &mr, sizeof(mr));
    } else if (s_mouse_dirty && uxQueueMessagesWaiting(s_mouse_q) == 0 && tud_hid_n_ready(mouse_inst)) {
        mouse_report_t r;
        taskENTER_CRITICAL(&s_mux);
        r.buttons = s_btn;
        r.x = (int16_t)take_clamped(&s_dx, 32767);
        r.y = (int16_t)take_clamped(&s_dy, 32767);
        r.wheel = (int8_t)take_clamped(&s_wheel, 127);
        r.pan = (int8_t)take_clamped(&s_pan, 127);
        s_mouse_dirty = s_dx || s_dy || s_wheel || s_pan;
        taskEXIT_CRITICAL(&s_mux);
        tud_hid_n_report(mouse_inst, RID_MOUSE, &r, sizeof(r));
    }
    if (s_abs_dirty && tud_hid_n_ready(abs_inst)) {
        abs_report_t r;
        taskENTER_CRITICAL(&s_mux);
        r = s_abs;
        s_abs.wheel = s_abs.pan = 0;
        s_abs_dirty = false;
        taskEXIT_CRITICAL(&s_mux);
        tud_hid_n_report(abs_inst, s_combo ? RID_ABS : 0, &r, sizeof(r));
    }
}

static void km_task(void *arg)
{
    for (;;) {
        vTaskDelay(1);
        /* キープアライブ: 何か押されたままホストが沈黙したら全解放 */
        int64_t now = esp_timer_get_time();
        taskENTER_CRITICAL(&s_mux);
        bool pressed = any_pressed();
        taskEXIT_CRITICAL(&s_mux);
        if (pressed && now - s_last_touch > KEEPALIVE_TIMEOUT_US) {
            ESP_LOGW(TAG, "keepalive timeout: release all");
            usb_km_release_all();
        }

        xSemaphoreTake(s_usb_lock, portMAX_DELAY);
        if (s_mode == USB_MODE_NONE) { /* USB を始める前の入力は溜めずに捨てる（始めるときに全解放する） */
            xQueueReset(s_kbd_q);
            xQueueReset(s_mouse_q);
            xQueueReset(s_cons_q);
            xQueueReset(s_sys_q);
        } else if (tud_mounted() && !tud_suspended()) {
            send_reports();
        }
        xSemaphoreGive(s_usb_lock);
    }
}

/* ---- TinyUSB callbacks ----------------------------------------------- */
uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance)
{
    switch (instance) {
    case HID_KBD: return s_combo ? desc_combo : desc_kbd;
    case HID_MOUSE: return desc_mouse;
    default: return desc_abs;
    }
}

uint16_t tud_hid_get_report_cb(uint8_t instance, uint8_t report_id, hid_report_type_t report_type,
                               uint8_t *buffer, uint16_t reqlen)
{
    if (instance == HID_KBD && report_type == HID_REPORT_TYPE_INPUT && reqlen >= 8 &&
        (report_id == 0 || report_id == RID_KBD)) {
        taskENTER_CRITICAL(&s_mux);
        memcpy(buffer, s_kbd, 8);
        taskEXIT_CRITICAL(&s_mux);
        return 8;
    }
    return 0;
}

void tud_hid_set_report_cb(uint8_t instance, uint8_t report_id, hid_report_type_t report_type,
                           uint8_t const *buffer, uint16_t bufsize)
{
    /* まとめた構成では Report ID 5（ブートプロトコル中は 0）。TinyUSB が先頭の Report ID を取り除いて渡す */
    if (instance == HID_KBD && report_type == HID_REPORT_TYPE_OUTPUT && bufsize >= 1 &&
        (report_id == 0 || report_id == RID_KBD)) {
        s_leds = buffer[0];
        if (s_led_cb) s_led_cb(s_leds);
    }
}

static void usb_event_cb(tinyusb_event_t *event, void *arg)
{
    switch (event->id) {
    case TINYUSB_EVENT_ATTACHED: s_mounted = true; s_suspended = false; break;
    case TINYUSB_EVENT_DETACHED: s_mounted = false; s_suspended = false; break;
    case TINYUSB_EVENT_SUSPENDED: s_suspended = true; break;
    case TINYUSB_EVENT_RESUMED: s_suspended = false; break;
    }
    if (event->id == TINYUSB_EVENT_DETACHED) {
        usb_km_release_all();
    }
    if (s_state_cb) s_state_cb(s_mounted, s_suspended);
}

void usb_km_init(usb_led_cb_t led_cb, usb_state_cb_t state_cb)
{
    s_led_cb = led_cb;
    s_state_cb = state_cb;
    s_usb_lock = xSemaphoreCreateMutex();
    s_kbd_q = xQueueCreate(64, 8);
    s_mouse_q = xQueueCreate(32, sizeof(mouse_report_t));
    s_cons_q = xQueueCreate(16, sizeof(s_cons));
    s_sys_q = xQueueCreate(8, sizeof(s_sys));
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(s_serial, sizeof(s_serial), "%02X%02X%02X%02X%02X%02X", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    /* PHY を最初に OTG へつないでおく。何もしないと内蔵の USB-Serial-JTAG（303A:1001）がつながったままで、
     * USB を始めるまでリモートから ESP32 の書き換え・フラッシュの読み出しができてしまう。
     * OTG の D+ プルアップは USB を始めるまで入らないので、リモートからは何も見えない。PHY は止めずに使い続ける */
    const usb_phy_config_t phy_conf = {
        .controller = USB_PHY_CTRL_OTG,
        .target = USB_PHY_TARGET_INT,
        .otg_mode = USB_OTG_MODE_DEVICE,
        .otg_speed = USB_PHY_SPEED_FULL,
    };
    esp_err_t err = usb_new_phy(&phy_conf, &s_phy);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "usb_new_phy: %s", esp_err_to_name(err));
    }
    xTaskCreatePinnedToCore(km_task, "km", 4096, NULL, 6, NULL, 1);
}

void usb_km_stop(void)
{
    if (s_mode == USB_MODE_NONE) {
        return;
    }
    xSemaphoreTake(s_usb_lock, portMAX_DELAY);
    tud_disconnect();
    vTaskDelay(pdMS_TO_TICKS(50)); /* TinyUSB のタスクが処理中の転送を終えるのを待つ（止めるときにタスクを消すため） */
    esp_err_t err = tinyusb_driver_uninstall();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "tinyusb_driver_uninstall: %s", esp_err_to_name(err));
    }
    s_mode = USB_MODE_NONE;
    s_mounted = s_suspended = false;
    s_leds = 0;
    xSemaphoreGive(s_usb_lock);
    usb_km_release_all();
    if (s_state_cb) s_state_cb(false, false);
    /* ホストが切断に気付いてから付け直す（短すぎると抜き差しと見なされないことがある） */
    vTaskDelay(pdMS_TO_TICKS(300));
}

esp_err_t usb_km_set_mode(usb_mode_t mode)
{
    if (mode >= USB_MODE_COUNT) {
        return ESP_ERR_INVALID_ARG;
    }
    if (mode == s_mode) {
        return ESP_OK;
    }
    usb_km_stop();
    static const uint16_t pids[] = {PID_KM, PID_KM_MSC, PID_KM_MSC_CDC};
    static const char *const names[] = {"remkm KM", "remkm KM+Storage", "remkm KM+Storage+Serial"};
    static const uint8_t *const cfgs[] = {s_cfg_km, s_cfg_km_msc, s_cfg_km_msc_cdc};
    const bool combo = mode == USB_MODE_KM_MSC_CDC;

    xSemaphoreTake(s_usb_lock, portMAX_DELAY);
    s_combo = combo;
    s_dev_desc.idProduct = pids[mode];
    s_strings[2] = names[mode];
    /* CDC 付きは IAD を使う複合デバイス（Windows が CDC の 2 インターフェースを 1 つの機能として扱う） */
    s_dev_desc.bDeviceClass = combo ? TUSB_CLASS_MISC : 0x00;
    s_dev_desc.bDeviceSubClass = combo ? MISC_SUBCLASS_COMMON : 0x00;
    s_dev_desc.bDeviceProtocol = combo ? MISC_PROTOCOL_IAD : 0x00;
    s_strings[6] = combo ? "remkm Serial" : "remkm Absolute Pointer"; /* CDC 付きでは絶対ポインタ用の文字列を CDC に回す */

    tinyusb_config_t cfg = {
        .port = TINYUSB_PORT_FULL_SPEED_0,
        .task = {.size = 4096, .priority = 5, .xCoreID = 1},
        .descriptor = {
            .device = &s_dev_desc,
            .string = s_strings,
            .string_count = sizeof(s_strings) / sizeof(s_strings[0]),
            .full_speed_config = cfgs[mode],
        },
        .phy = {.skip_setup = true}, /* usb_km_init でつないだものを使い続ける */
        .event_cb = usb_event_cb,
    };
    esp_err_t err = tinyusb_driver_install(&cfg);
    if (err == ESP_OK) {
        s_mode = mode;
    }
    xSemaphoreGive(s_usb_lock);
    usb_km_release_all(); /* 始める前・作り直す前に押されていたものを残さない */
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "tinyusb_driver_install: %s", esp_err_to_name(err));
        return err;
    }
    ESP_LOGI(TAG, "USB started (PID %04X, mode=%d)", s_dev_desc.idProduct, mode);
    return ESP_OK;
}
