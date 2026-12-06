/* 基板の RGB LED（WS2812）による状態表示。RMT の bytes encoder で直接駆動する。 */
#include "status_led.h"

#include "driver/rmt_tx.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "sdkconfig.h"

static const char *TAG = "led";

#define RES_HZ 10000000           /* 1 tick = 0.1 µs */
#define PERIOD_MS 20
#define HOST_TIMEOUT_US (3000 * 1000)  /* 手元アプリは 1 秒ごとに FOCUS を送る */
#define ACTIVITY_US (100 * 1000)
#define ERROR_US (150 * 1000)
#define BOOT_US (300 * 1000)
#define BREATH_US (3000 * 1000)

static rmt_channel_handle_t s_chan;
static rmt_encoder_handle_t s_enc;
static volatile focus_t s_focus = FOCUS_NONE;
static volatile int64_t s_host_seen = -HOST_TIMEOUT_US;
static volatile bool s_mounted, s_suspended;
static volatile int64_t s_activity = -ACTIVITY_US;
static volatile int64_t s_error = -ERROR_US;
static volatile int64_t s_pair_until;

void status_led_focus(focus_t f) { s_focus = f; }
void status_led_host_seen(void) { s_host_seen = esp_timer_get_time(); }
void status_led_usb(bool mounted, bool suspended) { s_mounted = mounted; s_suspended = suspended; }
void status_led_activity(void) { s_activity = esp_timer_get_time(); }
void status_led_error(void) { s_error = esp_timer_get_time(); }
void status_led_pairing(int64_t until_us) { s_pair_until = until_us; }

typedef struct { uint8_t r, g, b; } rgb_t;

#define B CONFIG_REMKM_LED_BRIGHTNESS
#define AT_LEAST_1(v) ((v) > 0 ? (v) : 1)  /* 暗くしても色が消えない・変わらないように */
static const rgb_t C_OFF = {0, 0, 0};
static const rgb_t C_WHITE = {AT_LEAST_1(B / 2), AT_LEAST_1(B / 2), AT_LEAST_1(B / 2)};
static const rgb_t C_RED = {B, 0, 0};
static const rgb_t C_GREEN = {0, B, 0};
static const rgb_t C_BLUE = {0, 0, B};
static const rgb_t C_MAGENTA = {B, 0, B};
static const rgb_t C_AMBER = {B, AT_LEAST_1(B * 2 / 5), 0};

static uint8_t scale1(uint8_t v, int num, int den)
{
    int s = (v * num + den / 2) / den;
    return v && s == 0 ? 1 : s;  /* 明滅の暗い側でも消灯しない */
}

static rgb_t scale(rgb_t c, int num, int den)
{
    return (rgb_t){scale1(c.r, num, den), scale1(c.g, num, den), scale1(c.b, num, den)};
}

static rgb_t compute(int64_t now)
{
    if (now < BOOT_US) return C_WHITE;
    if (now - s_error < ERROR_US) return C_RED;
    if (now < s_pair_until) return (now / 250000) & 1 ? C_OFF : C_MAGENTA; /* 2 Hz */

    rgb_t c;
    if (!s_mounted) {
        c = C_RED;
    } else if (s_focus == FOCUS_NONE || now - s_host_seen > HOST_TIMEOUT_US) {
        c = C_AMBER;
    } else {
        c = s_focus == FOCUS_REMOTE ? C_BLUE : C_GREEN;
    }
    if (now - s_activity < ACTIVITY_US) {
        return (now / 40000) & 1 ? C_OFF : c;  /* アクセス中は 12.5 Hz で点滅 */
    }
    if (s_mounted && s_suspended) {  /* 三角波で 1/8..1 */
        int ph = (int)(now % BREATH_US * 2000 / BREATH_US);  /* 0..1999 */
        int lvl = ph < 1000 ? ph : 2000 - ph;
        return scale(c, 125 + lvl * 875 / 1000, 1000);
    }
    return c;
}

static void show(rgb_t c)
{
    uint8_t grb[3] = {c.g, c.r, c.b};
    rmt_transmit_config_t tc = {.loop_count = 0};
    if (rmt_transmit(s_chan, s_enc, grb, sizeof(grb), &tc) == ESP_OK) {
        rmt_tx_wait_all_done(s_chan, 100);
    }
}

static void led_task(void *arg)
{
    rgb_t last = {1, 2, 3};
    bool first = true;
    for (;;) {
        rgb_t c = compute(esp_timer_get_time());
        if (first || c.r != last.r || c.g != last.g || c.b != last.b) {
            show(c);
            last = c;
            first = false;
        }
        vTaskDelay(pdMS_TO_TICKS(PERIOD_MS));
    }
}

void status_led_start(void)
{
#if CONFIG_REMKM_LED_GPIO >= 0
    rmt_tx_channel_config_t cc = {
        .gpio_num = CONFIG_REMKM_LED_GPIO,
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = RES_HZ,
        .mem_block_symbols = 48,
        .trans_queue_depth = 2,
    };
    /* WS2812: 0 = 0.3 µs H + 0.9 µs L、1 = 0.9 µs H + 0.3 µs L、GRB の MSB から */
    rmt_bytes_encoder_config_t ec = {
        .bit0 = {.level0 = 1, .duration0 = 3, .level1 = 0, .duration1 = 9},
        .bit1 = {.level0 = 1, .duration0 = 9, .level1 = 0, .duration1 = 3},
        .flags.msb_first = 1,
    };
    esp_err_t err = rmt_new_tx_channel(&cc, &s_chan);
    if (err == ESP_OK) err = rmt_new_bytes_encoder(&ec, &s_enc);
    if (err == ESP_OK) err = rmt_enable(s_chan);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "init failed: %s", esp_err_to_name(err));
        return;
    }
    xTaskCreatePinnedToCore(led_task, "led", 3072, NULL, 2, NULL, 0);
    ESP_LOGI(TAG, "status LED on GPIO%d", CONFIG_REMKM_LED_GPIO);
#endif
}
