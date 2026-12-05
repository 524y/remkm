#include "zfs.h"

#include <string.h>
#include "esp_heap_caps.h"
#include "miniz.h"
#include "proto.h"
#include "storage.h"

/* ROM の tdefl は 2 KiB で約 2.7 ms と遅い（固定的なコストが大きい）ので、探索は最小限にする。
 * 1 ブロックの処理時間がその間のキー入力の遅延にもなる */
#define ZFS_FLAGS (4 | TDEFL_GREEDY_PARSING_FLAG)

static uint8_t s_raw[ZFS_BLOCK_MAX];
static tinfl_decompressor s_inf;
static tdefl_compressor *s_def; /* 約 320 KiB。初回に PSRAM へ確保 */

int zfs_write(const char *name, uint32_t offset, uint16_t rawlen, const uint8_t *z, size_t zlen)
{
    if (rawlen == 0 || rawlen > ZFS_BLOCK_MAX) {
        return ST_BAD_REQUEST;
    }
    tinfl_init(&s_inf);
    size_t in = zlen, out = rawlen;
    tinfl_status st = tinfl_decompress(&s_inf, z, &in, s_raw, s_raw, &out, TINFL_FLAG_USING_NON_WRAPPING_OUTPUT_BUF);
    if (st != TINFL_STATUS_DONE || out != rawlen) {
        return ST_BAD_REQUEST;
    }
    return storage_write(name, offset, s_raw, rawlen);
}

int zfs_read(const char *name, uint32_t offset, uint16_t rawlen, uint8_t *out, size_t max, size_t *out_len)
{
    *out_len = 0;
    if (max < 4) {
        return ST_ERR;
    }
    if (rawlen > ZFS_BLOCK_MAX) {
        rawlen = ZFS_BLOCK_MAX;
    }
    size_t n = 0;
    int st = storage_read(name, offset, s_raw, rawlen, &n);
    if (st != ST_OK) {
        return st;
    }
    if (!s_def) {
        s_def = heap_caps_malloc(sizeof(tdefl_compressor), MALLOC_CAP_SPIRAM);
    }
    if (n > 0 && s_def) {
        tdefl_init(s_def, NULL, NULL, ZFS_FLAGS);
        size_t in = n, o = max - 3;
        if (tdefl_compress(s_def, s_raw, &in, out + 3, &o, TDEFL_FINISH) == TDEFL_STATUS_DONE && in == n) {
            out[0] = 1;
            out[1] = n & 0xFF;
            out[2] = n >> 8;
            *out_len = 3 + o;
            return ST_OK;
        }
    }
    size_t k = n < max - 3 ? n : max - 3; /* 縮まない: 入るだけ生で返す */
    out[0] = 0;
    out[1] = k & 0xFF;
    out[2] = k >> 8;
    memcpy(out + 3, s_raw, k);
    *out_len = 3 + k;
    return ST_OK;
}
