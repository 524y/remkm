#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

#define STORAGE_BASE_PATH "/disk"

typedef enum { MEDIA_LOCAL = 0, MEDIA_REMOTE = 1 } media_owner_t;

typedef void (*storage_owner_cb_t)(media_owner_t owner);

/* MSC ドライバと PSRAM ブロックデバイスを用意する（1 回だけ。USB を止めている間＝tinyusb_driver_install より前に呼ぶ） */
esp_err_t storage_init(size_t bytes, storage_owner_cb_t cb);
bool storage_enabled(void);
uint32_t storage_size_kib(void);
media_owner_t storage_owner(void);
esp_err_t storage_set_owner(media_owner_t owner);

/* owner == LOCAL のときのみ。戻り値は ST_* */
int storage_format(void);
/* start 番目のエントリから入るだけ。out[0] = 続きがあれば 1 */
int storage_list(uint16_t start, uint8_t *out, size_t max, size_t *out_len);
int storage_read(const char *name, uint32_t offset, uint8_t *out, size_t max, size_t *out_len);
int storage_write(const char *name, uint32_t offset, const uint8_t *data, size_t len);
int storage_delete(const char *name);
/* mtime は FAT に入れる日時（ローカル時刻を UTC とみなした epoch 秒） */
int storage_utime(const char *name, uint32_t mtime);
