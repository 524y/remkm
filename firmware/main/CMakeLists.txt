idf_component_register(SRCS "main.c" "frame.c" "link.c" "usb_km.c" "storage.c" "zfs.c" "status_led.c" "ble_link.c" "cdc_relay.c"
                       INCLUDE_DIRS "."
                       PRIV_REQUIRES fatfs vfs esp_psram nvs_flash esp_driver_uart esp_driver_rmt esp_timer esp_rom
                                     esp_blockdev esp_blockdev_util bt)
