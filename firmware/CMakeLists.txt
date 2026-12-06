cmake_minimum_required(VERSION 3.16)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(remkm)

# リモートの「取り出し」（SCSI START STOP UNIT, LoEj=1 Start=0）で media を local に戻すため、
# esp_tinyusb の tud_msc_start_stop_cb を弱いシンボルにして main/storage.c の定義を優先させる。
# esp_tinyusb の実装は auto_mount_off（所有権をホストのコマンドで切り替えるため必要）だと何もしない。
# 呼び出し元の TinyUSB（msc_device.c）は同じ .o に弱い既定実装を持つので -Wl,--wrap では差し替えられない。
# （ライブラリの POST_BUILD は別ディレクトリから付けられないので、最終リンクの直前に行う。何度行っても同じ結果）
idf_component_get_property(esp_tinyusb_lib espressif__esp_tinyusb COMPONENT_LIB)
idf_build_get_property(project_elf EXECUTABLE)
add_custom_command(TARGET ${project_elf} PRE_LINK
    COMMAND ${CMAKE_OBJCOPY} --weaken-symbol=tud_msc_start_stop_cb $<TARGET_FILE:${esp_tinyusb_lib}>
    VERBATIM)
