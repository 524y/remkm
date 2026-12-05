#pragma once
#include <stddef.h>
#include <stdint.h>

/* 圧縮付きファイル転送（raw deflate。伸長・圧縮は ESP32-S3 ROM の miniz）。docs/protocol.md 参照 */
#define ZFS_BLOCK_MAX 8192

/* z（raw deflate）を伸長し、rawlen バイトを offset に書く。戻り値は ST_* */
int zfs_write(const char *name, uint32_t offset, uint16_t rawlen, const uint8_t *z, size_t zlen);
/* offset から最大 rawlen バイトを読み、out に flags:u8 n:u16 data を作る（max に収まらなければ非圧縮で入るだけ） */
int zfs_read(const char *name, uint32_t offset, uint16_t rawlen, uint8_t *out, size_t max, size_t *out_len);
