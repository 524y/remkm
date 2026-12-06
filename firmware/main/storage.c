/* PSRAM 上の RAM ディスクを USB MSC で公開する。
 * 所有権（USB=リモート PC / APP=ESP32）の切替は esp_tinyusb の mount point 機能を使う。
 * APP 側にある間、リモート PC には「メディアなし」と応答される。 */
#include "storage.h"

#include <dirent.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include <utime.h>
#include "esp_blockdev/memory.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "tusb.h"
#include "tinyusb_msc.h"
#include "proto.h"
#include "status_led.h"

static const char *TAG = "storage";

static tinyusb_msc_storage_handle_t s_msc;
static esp_blockdev_handle_t s_bdev;
static uint32_t s_kib;
static SemaphoreHandle_t s_lock;
static storage_owner_cb_t s_cb;
static TaskHandle_t s_eject_task;

/* MSC（リモート PC）と FATFS（ESP32 側）のどちらの読み書きも LED のアクセス表示に出す */
static const esp_blockdev_ops_t *s_ops_orig;
static esp_blockdev_ops_t s_ops;

static esp_err_t led_read(esp_blockdev_handle_t h, uint8_t *dst, size_t dst_size, uint64_t addr, size_t len)
{
    status_led_activity();
    return s_ops_orig->read(h, dst, dst_size, addr, len);
}

static esp_err_t led_write(esp_blockdev_handle_t h, const uint8_t *src, uint64_t addr, size_t len)
{
    status_led_activity();
    return s_ops_orig->write(h, src, addr, len);
}

static void msc_event_cb(tinyusb_msc_storage_handle_t handle, tinyusb_msc_event_t *event, void *arg)
{
    if (event->id == TINYUSB_MSC_EVENT_MOUNT_COMPLETE && s_cb) {
        s_cb(event->mount_point == TINYUSB_MSC_STORAGE_MOUNT_USB ? MEDIA_REMOTE : MEDIA_LOCAL);
    }
}

/* リモートの「取り出し」で media を local に戻す。切替は FAT のマウントを伴うので、
 * TinyUSB のタスク（SCSI 処理中）ではなく専用タスクで行う */
static void eject_task(void *arg)
{
    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        if (storage_owner() == MEDIA_REMOTE) {
            ESP_LOGI(TAG, "ejected by remote -> local");
            storage_set_owner(MEDIA_LOCAL);  /* MOUNT_COMPLETE → on_owner → EVENT_MEDIA */
        }
    }
}

/* esp_tinyusb の同名関数より優先される（CMakeLists.txt で向こうを弱いシンボルにしている） */
bool tud_msc_start_stop_cb(uint8_t lun, uint8_t power_condition, bool start, bool load_eject)
{
    (void)lun;
    (void)power_condition;
    if (load_eject && !start && s_eject_task) {
        xTaskNotifyGive(s_eject_task);
    }
    return true;
}

esp_err_t storage_init(size_t bytes, storage_owner_cb_t cb)
{
    s_cb = cb;
    s_lock = xSemaphoreCreateMutex();
    esp_blockdev_geometry_t geo = {
        .disk_size = bytes,
        .read_size = 512, .write_size = 512, .erase_size = 512,
        .recommended_read_size = 512, .recommended_write_size = 512, .recommended_erase_size = 512,
    };
    esp_err_t err = esp_blockdev_memory_create_with_heap_caps(&geo, MALLOC_CAP_SPIRAM, &s_bdev);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "blockdev create failed: %s", esp_err_to_name(err));
        return err;
    }
    s_ops_orig = s_bdev->ops;
    s_ops = *s_ops_orig;
    s_ops.read = led_read;
    s_ops.write = led_write;
    s_bdev->ops = &s_ops;

    tinyusb_msc_driver_config_t drv = {
        .user_flags.auto_mount_off = 1,  /* 所有権はホストからのコマンドで明示的に切り替える */
        .callback = msc_event_cb,
    };
    err = tinyusb_msc_install_driver(&drv);
    if (err != ESP_OK) {
        return err;
    }
    tinyusb_msc_storage_config_t cfg = {
        .medium.blockdev = s_bdev,
        .fat_fs = {
            .base_path = STORAGE_BASE_PATH,
            .config = {.max_files = 4, .format_if_mount_failed = true, .allocation_unit_size = 0},
            .do_not_format = false,
            .format_flags = FM_FAT | FM_SFD,
        },
        /* APP でマウント（未フォーマットならフォーマットされる）。起動直後の RAM ディスクは空で、
         * リモートが書いた内容は手元に控えがないまま電源断で消えるので、手元アプリが同期して
         * MEDIA remote を送るまで USB には渡さない（リモートからは「メディアなし」） */
        .mount_point = TINYUSB_MSC_STORAGE_MOUNT_APP,
    };
    err = tinyusb_msc_new_storage_blockdev(&cfg, &s_msc);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "msc storage failed: %s", esp_err_to_name(err));
        return err;
    }
    s_kib = bytes / 1024;
    xTaskCreate(eject_task, "msc_eject", 3072, NULL, 5, &s_eject_task);
    ESP_LOGI(TAG, "ramdisk %u KiB in PSRAM (media local)", (unsigned)s_kib);
    return ESP_OK;
}

bool storage_enabled(void) { return s_msc != NULL; }
uint32_t storage_size_kib(void) { return s_kib; }

media_owner_t storage_owner(void)
{
    tinyusb_msc_mount_point_t mp = TINYUSB_MSC_STORAGE_MOUNT_APP; /* ストレージがなければ local（リモートには何も見せていない） */
    if (s_msc) {
        tinyusb_msc_get_storage_mount_point(s_msc, &mp);
    }
    return mp == TINYUSB_MSC_STORAGE_MOUNT_USB ? MEDIA_REMOTE : MEDIA_LOCAL;
}

esp_err_t storage_set_owner(media_owner_t owner)
{
    if (!s_msc) {
        return ESP_ERR_INVALID_STATE;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    esp_err_t err = ESP_OK;
    if (storage_owner() != owner) {
        err = tinyusb_msc_set_storage_mount_point(
            s_msc, owner == MEDIA_REMOTE ? TINYUSB_MSC_STORAGE_MOUNT_USB : TINYUSB_MSC_STORAGE_MOUNT_APP);
    }
    xSemaphoreGive(s_lock);
    return err;
}

/* ---- file ops (LOCAL only) ------------------------------------------ */
static int errno_to_status(int e)
{
    switch (e) {
    case ENOENT: return ST_NOT_FOUND;
    case ENOSPC: return ST_NO_SPACE;
    case EINVAL:
    case ENAMETOOLONG: return ST_BAD_REQUEST;
    default: return ST_ERR;
    }
}

static bool valid_name(const char *name)
{
    size_t n = strlen(name);
    return n > 0 && n < 200 && !strpbrk(name, "/\\:") && strcmp(name, ".") && strcmp(name, "..");
}

#define BEGIN_LOCAL()                                       \
    if (!s_msc) return ST_DISABLED;                         \
    xSemaphoreTake(s_lock, portMAX_DELAY);                  \
    if (storage_owner() != MEDIA_LOCAL) {                   \
        xSemaphoreGive(s_lock);                             \
        return ST_BUSY;                                     \
    }
#define END_LOCAL() xSemaphoreGive(s_lock)

int storage_format(void)
{
    BEGIN_LOCAL();
    esp_err_t err = tinyusb_msc_format_storage(s_msc);
    END_LOCAL();
    return err == ESP_OK ? ST_OK : ST_ERR;
}

int storage_list(uint16_t start, uint8_t *out, size_t max, size_t *out_len)
{
    BEGIN_LOCAL();
    size_t o = 1;
    out[0] = 0;
    unsigned idx = 0;
    int st = ST_OK;
    DIR *d = opendir(STORAGE_BASE_PATH);
    if (!d) {
        st = errno_to_status(errno);
    } else {
        struct dirent *e;
        char path[300];
        while ((e = readdir(d)) != NULL) {
            if (e->d_type == DT_DIR) {
                continue;
            }
            size_t nl = strlen(e->d_name);
            if (nl > 255 || idx++ < start) {
                continue;
            }
            if (o + 9 + nl > max) {
                out[0] = 1; /* 入りきらない。続きは start を進めて要求してもらう */
                break;
            }
            struct stat stt;
            snprintf(path, sizeof(path), STORAGE_BASE_PATH "/%s", e->d_name);
            bool ok = stat(path, &stt) == 0;
            uint32_t sz = ok ? (uint32_t)stt.st_size : 0;
            uint32_t mt = ok ? (uint32_t)stt.st_mtime : 0;
            memcpy(out + o, &sz, 4);
            memcpy(out + o + 4, &mt, 4);
            out[o + 8] = (uint8_t)nl;
            memcpy(out + o + 9, e->d_name, nl);
            o += 9 + nl;
        }
        closedir(d);
    }
    *out_len = o;
    END_LOCAL();
    return st;
}

int storage_read(const char *name, uint32_t offset, uint8_t *out, size_t max, size_t *out_len)
{
    if (!valid_name(name)) return ST_BAD_REQUEST;
    BEGIN_LOCAL();
    char path[300];
    snprintf(path, sizeof(path), STORAGE_BASE_PATH "/%s", name);
    int st = ST_OK;
    *out_len = 0;
    FILE *f = fopen(path, "rb");
    if (!f) {
        st = errno_to_status(errno);
    } else {
        if (fseek(f, offset, SEEK_SET) == 0) {
            *out_len = fread(out, 1, max, f);
        }
        fclose(f);
    }
    END_LOCAL();
    return st;
}

int storage_write(const char *name, uint32_t offset, const uint8_t *data, size_t len)
{
    if (!valid_name(name)) return ST_BAD_REQUEST;
    BEGIN_LOCAL();
    char path[300];
    snprintf(path, sizeof(path), STORAGE_BASE_PATH "/%s", name);
    int st = ST_OK;
    FILE *f = fopen(path, offset == 0 ? "wb" : "r+b");
    if (!f) {
        st = errno_to_status(errno);
    } else {
        if (fseek(f, offset, SEEK_SET) != 0) {
            st = ST_BAD_REQUEST;
        } else if (len && fwrite(data, 1, len, f) != len) {
            st = ST_NO_SPACE;
        }
        if (fclose(f) != 0 && st == ST_OK) {
            st = ST_NO_SPACE;
        }
    }
    END_LOCAL();
    return st;
}

int storage_delete(const char *name)
{
    if (!valid_name(name)) return ST_BAD_REQUEST;
    BEGIN_LOCAL();
    char path[300];
    snprintf(path, sizeof(path), STORAGE_BASE_PATH "/%s", name);
    int st = unlink(path) == 0 ? ST_OK : errno_to_status(errno);
    END_LOCAL();
    return st;
}

int storage_utime(const char *name, uint32_t mtime)
{
    if (!valid_name(name)) return ST_BAD_REQUEST;
    BEGIN_LOCAL();
    char path[300];
    snprintf(path, sizeof(path), STORAGE_BASE_PATH "/%s", name);
    struct utimbuf t = {.actime = (time_t)mtime, .modtime = (time_t)mtime};
    int st = utime(path, &t) == 0 ? ST_OK : errno_to_status(errno);
    END_LOCAL();
    return st;
}
