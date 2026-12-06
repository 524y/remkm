/* BLE（NimBLE ペリフェラル）によるローカル PC との経路。docs/protocol.md の「物理層（BLE）」参照。
 *
 * - GATT サービス 1 つに、ホスト→デバイスの RX（Write Without Response）と
 *   デバイス→ホストの TX（Notify）。UART と同じ COBS フレームのバイト列をそのまま流す
 * - 読み書きは LE Secure Connections で暗号化・認証（パスキー）・ボンド済みのリンクだけ
 * - ペアリングは UART から BLE_PAIR を受けた後の BLE_PAIR_WINDOW_S 秒だけ。それ以外は
 *   ボンド済みでない相手との接続をすぐ切る
 * - ボンドは BLE_MAX_BONDS 台まで（手元 PC ごとに 1 つ）。上限なら BLE_PAIR を断り、古いボンドを黙って消さない。
 *   同時に接続できるのは 1 台。受付中は、ペアリングする相手のために接続の枠を空けておく（ボンド済みの相手は切る）
 */
#include "ble_link.h"

#include <string.h>
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "host/ble_hs.h"
#include "host/util/util.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"
#include "link.h"
#include "status_led.h"

void ble_store_config_init(void);

static const char *TAG = "ble";

#define DEVICE_NAME "remkm"
#define RX_SB_BYTES 8192   /* ホストは応答待ちなしで最大 4 フレーム（約 4 KiB）送る */
#define TX_SB_BYTES 8192
#define TX_CHUNK_MAX 512   /* ATT の値の最大長 */

/* 0ad3108a-1c48-4d1c-bb75-660dfb67a24X（X=0 サービス, 1 RX, 2 TX）。NimBLE はリトルエンディアンで持つ */
#define REMKM_UUID(x) BLE_UUID128_INIT(0x40 + (x), 0xa2, 0x67, 0xfb, 0x0d, 0x66, 0x75, 0xbb, \
                                       0x1c, 0x4d, 0x48, 0x1c, 0x8a, 0x10, 0xd3, 0x0a)
static const ble_uuid128_t s_svc_uuid = REMKM_UUID(0);
static const ble_uuid128_t s_rx_uuid = REMKM_UUID(1);
static const ble_uuid128_t s_tx_uuid = REMKM_UUID(2);

static uint16_t s_tx_handle;
static uint8_t s_own_addr_type;
static volatile uint16_t s_conn = BLE_HS_CONN_HANDLE_NONE;
static volatile bool s_secure, s_subscribed;
static volatile uint16_t s_mtu = 23, s_itvl;
static volatile int64_t s_pair_until; /* 0 = 受付なし */
static uint32_t s_passkey;
static bool s_expect_set;
static uint8_t s_expect[6]; /* リトルエンディアン（NimBLE の ble_addr_t.val と同じ） */
static StreamBufferHandle_t s_rx_sb, s_tx_sb;

static int gap_event(struct ble_gap_event *ev, void *arg);

static bool pair_open(void)
{
    return s_pair_until && esp_timer_get_time() < s_pair_until;
}

static void pair_close(void)
{
    s_pair_until = 0;
    status_led_pairing(0);
}

static bool peer_bonded(const ble_addr_t *a)
{
    struct ble_store_key_sec k = {.peer_addr = *a};
    struct ble_store_value_sec v;
    return ble_store_read_peer_sec(&k, &v) == 0;
}

static void addr_str(const uint8_t *le, char *out)
{
    sprintf(out, "%02X:%02X:%02X:%02X:%02X:%02X", le[5], le[4], le[3], le[2], le[1], le[0]);
}

/* 表記順 ⇔ リトルエンディアン（どちらの向きも同じ） */
static void addr_flip(const uint8_t *in, uint8_t *out)
{
    for (int i = 0; i < 6; i++) out[i] = in[5 - i];
}

/* 識別アドレス（リトルエンディアン）がボンド済みなら、型も含めて *out に入れる */
static bool find_bonded(const uint8_t *le, ble_addr_t *out)
{
    ble_addr_t peers[BLE_MAX_BONDS];
    int n = 0;
    if (ble_store_util_bonded_peers(peers, &n, BLE_MAX_BONDS) != 0) {
        return false;
    }
    for (int i = 0; i < n; i++) {
        if (memcmp(peers[i].val, le, 6) == 0) {
            *out = peers[i];
            return true;
        }
    }
    return false;
}

static int bond_count(void)
{
    int n = 0;
    return ble_store_util_count(BLE_STORE_OBJ_TYPE_PEER_SEC, &n) == 0 ? n : 0;
}

/* 保存先が一杯のとき。NimBLE 既定（ble_store_util_status_rr）は最も古いボンドを消して空けるが、
 * 黙ってほかの手元 PC を外さないよう、保存を断る（BLE_PAIR で先に上限を確かめているので、通常は起きない） */
static int store_status(struct ble_store_status_event *ev, void *arg)
{
    if (ev->event_code == BLE_STORE_EVENT_OVERFLOW) {
        ESP_LOGW(TAG, "bond store full (obj %d); not evicting", ev->overflow.obj_type);
        return BLE_HS_ESTORE_CAP;
    }
    return 0;
}

/* --- GATT ------------------------------------------------------------ */

static int chr_access(uint16_t conn, uint16_t attr, struct ble_gatt_access_ctxt *ctxt, void *arg)
{
    if (ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR) {
        return 0; /* TX は通知専用。読むと暗号化を促すだけ */
    }
    if (ctxt->op != BLE_GATT_ACCESS_OP_WRITE_CHR) {
        return BLE_ATT_ERR_UNLIKELY;
    }
    if (!s_secure) {
        return BLE_ATT_ERR_INSUFFICIENT_AUTHEN;
    }
    for (const struct os_mbuf *om = ctxt->om; om; om = SLIST_NEXT(om, om_next)) {
        /* 詰まったら少し待つ（その間はリンク層が送信を止める） */
        size_t sent = xStreamBufferSend(s_rx_sb, om->om_data, om->om_len, pdMS_TO_TICKS(200));
        if (sent < om->om_len) {
            ESP_LOGW(TAG, "rx overflow (%u bytes dropped)", (unsigned)(om->om_len - sent));
            break;
        }
    }
    return 0;
}

static const struct ble_gatt_svc_def s_svcs[] = {
    {
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = &s_svc_uuid.u,
        .characteristics = (struct ble_gatt_chr_def[]){
            {
                .uuid = &s_rx_uuid.u,
                .access_cb = chr_access,
                .flags = BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_ENC |
                         BLE_GATT_CHR_F_WRITE_AUTHEN,
            },
            {
                .uuid = &s_tx_uuid.u,
                .access_cb = chr_access,
                .val_handle = &s_tx_handle,
                .flags = BLE_GATT_CHR_F_NOTIFY | BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC |
                         BLE_GATT_CHR_F_READ_AUTHEN,
            },
            {0},
        },
    },
    {0},
};

/* --- GAP ------------------------------------------------------------- */

static void advertise(void)
{
    struct ble_hs_adv_fields f = {0};
    f.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    f.uuids128 = &s_svc_uuid;
    f.num_uuids128 = 1;
    f.uuids128_is_complete = 1;
    int rc = ble_gap_adv_set_fields(&f);
    if (rc == 0) {
        struct ble_hs_adv_fields r = {0};
        r.name = (const uint8_t *)DEVICE_NAME;
        r.name_len = strlen(DEVICE_NAME);
        r.name_is_complete = 1;
        rc = ble_gap_adv_rsp_set_fields(&r);
    }
    if (rc == 0) {
        struct ble_gap_adv_params p = {
            .conn_mode = BLE_GAP_CONN_MODE_UND,
            .disc_mode = BLE_GAP_DISC_MODE_GEN,
            .itvl_min = BLE_GAP_ADV_ITVL_MS(100),
            .itvl_max = BLE_GAP_ADV_ITVL_MS(150),
        };
        rc = ble_gap_adv_start(s_own_addr_type, NULL, BLE_HS_FOREVER, &p, gap_event, NULL);
    }
    if (rc != 0 && rc != BLE_HS_EALREADY) {
        ESP_LOGE(TAG, "advertise failed: %d", rc);
    }
}

/* キー入力の遅延を減らすため、接続間隔を短くするよう求める。
 * 接続直後に PHY・データ長の変更と同時に出すと、手元 PC（Realtek）との間で監視タイムアウトで切れた。
 * 暗号化が済んでから接続間隔だけを要求する（PHY とデータ長は手元 PC 側に任せる） */
static void tune_link(uint16_t conn)
{
    struct ble_gap_upd_params up = {
        .itvl_min = 6,   /* 7.5 ms */
        .itvl_max = 12,  /* 15 ms */
        .latency = 0,
        .supervision_timeout = 200, /* 2 s。切断を早く検出して全解放する */
    };
    int rc = ble_gap_update_params(conn, &up);
    if (rc) ESP_LOGW(TAG, "update_params: %d", rc);
}

static void reject(uint16_t conn, const char *why)
{
    ESP_LOGW(TAG, "disconnect: %s", why);
    ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
}

static int gap_event(struct ble_gap_event *ev, void *arg)
{
    struct ble_gap_conn_desc d;
    char as[18];

    switch (ev->type) {
    case BLE_GAP_EVENT_CONNECT:
        if (ev->connect.status != 0) {
            advertise();
            return 0;
        }
        s_conn = ev->connect.conn_handle;
        s_secure = s_subscribed = false;
        s_mtu = 23;
        if (ble_gap_conn_find(s_conn, &d) != 0) {
            return 0;
        }
        s_itvl = d.conn_itvl;
        addr_str(d.peer_id_addr.val, as);
        if (pair_open()) {
            /* 受付中は、ペアリングする相手のために枠を空けておく（ほかの手元 PC の手元アプリが 3 秒ごとにつなぎに来る） */
            if (peer_bonded(&d.peer_id_addr)) {
                reject(s_conn, "pairing in progress (bonded peer)");
            } else {
                ESP_LOGI(TAG, "connected: %s (pairing)", as);
            }
        } else if (peer_bonded(&d.peer_id_addr)) {
            ESP_LOGI(TAG, "connected: %s (bonded)", as);
            ble_gap_security_initiate(s_conn); /* 保存した鍵で暗号化を始めてもらう */
        } else {
            reject(s_conn, "not bonded and not in pairing mode");
        }
        return 0;

    case BLE_GAP_EVENT_DISCONNECT:
        ESP_LOGI(TAG, "disconnected (reason 0x%x)", ev->disconnect.reason);
        s_conn = BLE_HS_CONN_HANDLE_NONE;
        s_secure = s_subscribed = false;
        link_ble_disconnected();
        advertise();
        return 0;

    case BLE_GAP_EVENT_ADV_COMPLETE:
        advertise();
        return 0;

    case BLE_GAP_EVENT_CONN_UPDATE:
        if (ble_gap_conn_find(ev->conn_update.conn_handle, &d) == 0) {
            s_itvl = d.conn_itvl;
            ESP_LOGI(TAG, "conn params: itvl=%u (x1.25ms) latency=%u timeout=%u", d.conn_itvl, d.conn_latency,
                     d.supervision_timeout);
        }
        return 0;

    case BLE_GAP_EVENT_MTU:
        s_mtu = ev->mtu.value;
        ESP_LOGI(TAG, "mtu %u", ev->mtu.value);
        return 0;

    case BLE_GAP_EVENT_SUBSCRIBE:
        if (ev->subscribe.attr_handle == s_tx_handle) {
            s_subscribed = ev->subscribe.cur_notify;
        }
        return 0;

    case BLE_GAP_EVENT_PASSKEY_ACTION: {
        struct ble_sm_io io = {.action = ev->passkey.params.action};
        if (io.action == BLE_SM_IOACT_DISP && pair_open()) {
            io.passkey = s_passkey;
            ble_sm_inject_io(ev->passkey.conn_handle, &io);
        } else {
            reject(ev->passkey.conn_handle, "pairing not allowed");
        }
        return 0;
    }

    case BLE_GAP_EVENT_REPEAT_PAIRING:
        if (!pair_open()) {
            return BLE_GAP_REPEAT_PAIRING_IGNORE;
        }
        if (ble_gap_conn_find(ev->repeat_pairing.conn_handle, &d) == 0) {
            ble_store_util_delete_peer(&d.peer_id_addr);
        }
        return BLE_GAP_REPEAT_PAIRING_RETRY;

    case BLE_GAP_EVENT_ENC_CHANGE:
        if (ble_gap_conn_find(ev->enc_change.conn_handle, &d) != 0) {
            return 0;
        }
        addr_str(d.peer_id_addr.val, as);
        if (ev->enc_change.status != 0 || !d.sec_state.encrypted || !d.sec_state.authenticated ||
            !d.sec_state.bonded) {
            /* パスキーを使わない（Just Works）ペアリングなどは認めない */
            ESP_LOGW(TAG, "%s: insecure link (status %d enc %d auth %d bond %d)", as, ev->enc_change.status,
                     d.sec_state.encrypted, d.sec_state.authenticated, d.sec_state.bonded);
            if (pair_open() && d.sec_state.bonded && !d.sec_state.authenticated) {
                ble_store_util_delete_peer(&d.peer_id_addr);
            }
            reject(ev->enc_change.conn_handle, "insecure link");
            return 0;
        }
        if (pair_open()) {
            if (s_expect_set && memcmp(d.peer_id_addr.val, s_expect, 6) != 0) {
                ble_store_util_delete_peer(&d.peer_id_addr);
                reject(ev->enc_change.conn_handle, "unexpected peer address");
                return 0;
            }
            if (!peer_bonded(&d.peer_id_addr)) { /* 保存できなかった（store_status が断った） */
                reject(ev->enc_change.conn_handle, "bond not stored");
                return 0;
            }
            pair_close();
            ESP_LOGI(TAG, "paired with %s", as);
        }
        s_secure = true;
        tune_link(ev->enc_change.conn_handle);
        return 0;

    default:
        return 0;
    }
}

/* --- tasks ----------------------------------------------------------- */

static void host_task(void *arg)
{
    nimble_port_run();
    nimble_port_freertos_deinit();
}

static void on_sync(void)
{
    ble_hs_util_ensure_addr(0);
    ble_hs_id_infer_auto(0, &s_own_addr_type);
    uint8_t a[6];
    char as[18];
    ble_hs_id_copy_addr(s_own_addr_type, a, NULL);
    addr_str(a, as);
    ESP_LOGI(TAG, "advertising as %s (%s)", DEVICE_NAME, as);
    advertise();
}

static void on_reset(int reason)
{
    ESP_LOGW(TAG, "host reset: %d", reason);
}

static void rx_task(void *arg)
{
    uint8_t buf[256];
    for (;;) {
        size_t n = xStreamBufferReceive(s_rx_sb, buf, sizeof(buf), portMAX_DELAY);
        if (n) {
            link_feed(LINK_BLE, buf, n);
        }
    }
}

static void tx_task(void *arg)
{
    static uint8_t buf[TX_CHUNK_MAX];
    for (;;) {
        size_t chunk = s_mtu > 3 ? s_mtu - 3 : 20;
        if (chunk > sizeof(buf)) chunk = sizeof(buf);
        size_t n = xStreamBufferReceive(s_tx_sb, buf, chunk, portMAX_DELAY);
        if (!n || !ble_link_ready()) {
            continue; /* 切断中に溜まった分は捨てる */
        }
        for (int tries = 0; tries < 250; tries++) { /* 送信バッファの空き待ち（最大約 0.5 秒） */
            struct os_mbuf *om = ble_hs_mbuf_from_flat(buf, n);
            int rc = om ? ble_gatts_notify_custom(s_conn, s_tx_handle, om) : BLE_HS_ENOMEM;
            if (rc == 0) break;
            if (rc != BLE_HS_ENOMEM && rc != BLE_HS_EBUSY) {
                ESP_LOGW(TAG, "notify failed: %d", rc);
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(2));
        }
    }
}

/* --- API ------------------------------------------------------------- */

bool ble_link_ready(void)
{
    return s_conn != BLE_HS_CONN_HANDLE_NONE && s_secure && s_subscribed;
}

void ble_link_send(const uint8_t *data, size_t n, bool droppable)
{
    if (!s_tx_sb) return;
    if (droppable) {
        if (xStreamBufferSpacesAvailable(s_tx_sb) >= n) {
            xStreamBufferSend(s_tx_sb, data, n, 0);
        }
        return;
    }
    xStreamBufferSend(s_tx_sb, data, n, pdMS_TO_TICKS(1000));
}

esp_err_t ble_link_pair_start(const uint8_t *expect, uint32_t *passkey)
{
    s_expect_set = expect != NULL;
    if (expect) {
        addr_flip(expect, s_expect);
        ble_addr_t a;
        if (find_bonded(s_expect, &a)) { /* ペアリングし直し: その相手の古いボンドだけ消す */
            ble_gap_unpair(&a);          /* つながっていれば切断もする */
        }
    }
    if (bond_count() >= BLE_MAX_BONDS) {
        ESP_LOGW(TAG, "pairing refused: %d bonds (max %d)", bond_count(), BLE_MAX_BONDS);
        return ESP_ERR_NO_MEM;
    }
    uint16_t conn = s_conn;
    if (conn != BLE_HS_CONN_HANDLE_NONE) { /* 接続は 1 つだけなので、ペアリングする相手のために空ける */
        ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
    }
    s_passkey = esp_random() % 1000000;
    *passkey = s_passkey;
    s_pair_until = esp_timer_get_time() + (int64_t)BLE_PAIR_WINDOW_S * 1000000;
    status_led_pairing(s_pair_until);
    ESP_LOGI(TAG, "pairing window open for %d s", BLE_PAIR_WINDOW_S);
    return ESP_OK;
}

esp_err_t ble_link_unpair(const uint8_t *addr)
{
    if (addr) {
        uint8_t le[6];
        char as[18];
        ble_addr_t a;
        addr_flip(addr, le);
        addr_str(le, as);
        if (!find_bonded(le, &a)) {
            return ESP_ERR_NOT_FOUND;
        }
        ble_gap_unpair(&a); /* ボンドを消し、その相手とつながっていれば切断する */
        ESP_LOGI(TAG, "bond removed: %s", as);
        return ESP_OK;
    }
    pair_close();
    uint16_t conn = s_conn;
    if (conn != BLE_HS_CONN_HANDLE_NONE) {
        ble_gap_terminate(conn, BLE_ERR_REM_USER_CONN_TERM);
    }
    ble_store_clear();
    ESP_LOGI(TAG, "bonds cleared");
    return ESP_OK;
}

void ble_link_get_status(ble_link_status_t *st)
{
    memset(st, 0, sizeof(*st));
    uint16_t conn = s_conn;
    st->connected = conn != BLE_HS_CONN_HANDLE_NONE;
    st->secure = st->connected && s_secure;
    st->bonds = bond_count();
    struct ble_gap_conn_desc d;
    if (st->connected && ble_gap_conn_find(conn, &d) == 0) {
        addr_flip(d.peer_id_addr.val, st->peer);
    }
    ble_addr_t peers[BLE_MAX_BONDS];
    int n = 0;
    if (ble_store_util_bonded_peers(peers, &n, BLE_MAX_BONDS) == 0) {
        st->n_bonded = n;
        for (int i = 0; i < n; i++) addr_flip(peers[i].val, st->bonded[i]);
    }
    if (pair_open()) {
        st->pair_left_s = (s_pair_until - esp_timer_get_time()) / 1000000 + 1;
    }
    st->mtu = st->connected ? s_mtu : 0;
    st->conn_itvl = st->connected ? s_itvl : 0;
    st->addr_type = s_own_addr_type;
    uint8_t a[6] = {0};
    ble_hs_id_copy_addr(s_own_addr_type, a, NULL);
    for (int i = 0; i < 6; i++) st->addr[i] = a[5 - i];
}

esp_err_t ble_link_start(void)
{
    s_rx_sb = xStreamBufferCreate(RX_SB_BYTES, 1);
    s_tx_sb = xStreamBufferCreate(TX_SB_BYTES, 1);
    if (!s_rx_sb || !s_tx_sb) {
        return ESP_ERR_NO_MEM;
    }
    esp_err_t err = nimble_port_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "nimble init failed: %s", esp_err_to_name(err));
        return err;
    }
    ble_hs_cfg.reset_cb = on_reset;
    ble_hs_cfg.sync_cb = on_sync;
    ble_hs_cfg.store_status_cb = store_status;
    /* ESP32 がパスキーを「表示」（実際は UART でホストへ渡す）し、ホストが入力する */
    ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_DISP_ONLY;
    ble_hs_cfg.sm_bonding = 1;
    ble_hs_cfg.sm_mitm = 1;
    ble_hs_cfg.sm_sc = 1;
    ble_hs_cfg.sm_our_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.sm_their_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;

    ble_svc_gap_init();
    ble_svc_gatt_init();
    int rc = ble_gatts_count_cfg(s_svcs);
    if (rc == 0) rc = ble_gatts_add_svcs(s_svcs);
    if (rc != 0) {
        ESP_LOGE(TAG, "gatt init failed: %d", rc);
        return ESP_FAIL;
    }
    ble_svc_gap_device_name_set(DEVICE_NAME);
    ble_att_set_preferred_mtu(517);
    ble_store_config_init();

    xTaskCreatePinnedToCore(rx_task, "ble_rx", 16384, NULL, 7, NULL, 0); /* ROM の tdefl がスタックを多く使う */
    xTaskCreate(tx_task, "ble_tx", 3072, NULL, 6, NULL);
    nimble_port_freertos_init(host_task);
    return ESP_OK;
}
