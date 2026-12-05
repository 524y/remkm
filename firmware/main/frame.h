#pragma once
#include <stddef.h>
#include <stdint.h>

#define FRAME_MAX_PAYLOAD 1024
#define FRAME_MAX_BODY (FRAME_MAX_PAYLOAD + 4)          /* type, seq, payload, crc16 */
#define FRAME_MAX_PAYLOAD_RESP (FRAME_MAX_PAYLOAD - 1)
#define FRAME_MAX_ENCODED (FRAME_MAX_BODY + FRAME_MAX_BODY / 254 + 3)

uint16_t crc16_ccitt(const uint8_t *data, size_t len);
/* COBS encode: returns encoded length (no delimiter) */
size_t cobs_encode(const uint8_t *in, size_t len, uint8_t *out);
/* COBS decode: returns decoded length, or -1 on error */
int cobs_decode(const uint8_t *in, size_t len, uint8_t *out, size_t out_max);
