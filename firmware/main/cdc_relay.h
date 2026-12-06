#pragma once
/* CDC-ACM（リモート PC の仮想シリアル）とローカル PC の間でバイト列を中継する。docs/protocol.md の CDC_WRITE / EVENT_CDC */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

/* tinyusb_driver_install の後に 1 回だけ呼ぶ（USB 構成を CDC 付きにしたとき。CDC 付きから先は構成を変えない） */
esp_err_t cdc_relay_start(void);
bool cdc_relay_enabled(void);
/* リモートでポートが開かれている（DTR=1） */
bool cdc_relay_dtr(void);
/* リモートへ送る。全部入れば ST_OK、入らなければ何も入れず ST_BUSY、ポートが開かれていなければ ST_NOT_OPEN */
int cdc_relay_write(const uint8_t *data, size_t len);
