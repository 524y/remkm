# CLAUDE.md

ESP32-S3 を USB HID（キーボード/マウス/メディアキー）+ MSC にして、ローカル Linux からリモート PC を操作するプロジェクト。
全体像と使い方は README.md、シリアルプロトコルは docs/protocol.md、残作業は docs/TODO.md、
設計中の機能（クリップボード共有・ストレージの扱いの見直し）は docs/design-clipboard.md、
リモートのスクリプト（clip.ps1）との CDC 上の形式は docs/script-protocol.md、
構造上の課題（2026-12-06 のレビュー）は docs/review-2026-12.md。

ユーザーとのやり取り・コメント・ドキュメントは日本語。

## 構成

- `firmware/` — ESP-IDF v6.1 + esp_tinyusb 3.x（C）
  - `main.c` コマンド処理 / `usb_km.c` USB ディスクリプタ・HID 送信（キュー方式）/ `storage.c` PSRAM RAM ディスク MSC
  - `link.c` フレーム送受信と経路の調停（UART 優先）・ESP_LOG を LOG フレームへ / `frame.c` COBS + CRC16
  - `ble_link.c` BLE（NimBLE GATT）経路・ペアリング（UART から BLE_PAIR を受けたときだけ）
  - `cdc_relay.c` CDC-ACM（リモートの仮想シリアル）とホストの間のバイト列の中継（USB 構成 cdc のとき）
- `host/remkm/` — Python（pyserial, evdev, bleak）
  - `agent.py` 手元アプリ（入力の横取り・転送・ホットキー）/ `translate.py` evdev→HID 変換（I/O なしの純粋ロジック）
  - `script.py` リモートのスクリプトとの CDC 上の行プロトコル（I/O なし、docs/script-protocol.md）/
    `scriptlink.py` `ScriptLink`（CDC の通信の層。別スレッド。HELLO・PING・本体の分割。機能はこの上に登録する）
  - `clip.py` クリップボード共有の状態（I/O なし）/ `clipboard.py` 手元のクリップボード（wl-clipboard / xclip）と
    `ClipShare`（ScriptLink の上のクリップボードの機能。別スレッド）
  - `connection.py` 手元アプリの接続・再接続（別スレッド。Device を開閉するのはここだけ）
  - `device.py` デバイス通信（UART / BLE を選ぶ）/ `ble.py` BLE 経路（bleak）とペアリング（BlueZ D-Bus）
  - `protocol.py` フレーミング / `keymap.py` キー対応表 / `cli.py` 確認用 CLI
- `host/tests/` — `test_*.py` は pytest 単体テスト、`e2e.py` は実機テスト

## コマンド

```sh
# 環境（初回）
python3 -m venv .venv && .venv/bin/pip install -r host/requirements.txt -r host/requirements-dev.txt
# ESP-IDF は ~/esp/esp-idf（v6.1.1）。/usr/bin/python3 は venv を作れないので mise の python3 で install.sh

# ファームウェア
. ~/esp/esp-idf/export.sh
cd firmware && idf.py build
idf.py -p /dev/serial/by-id/usb-1a86_USB_Single_Serial_*-if00 -b 921600 flash

# 単体テスト
cd host && ../.venv/bin/python -m pytest -q tests/test_*.py

# 実機 E2E（ネイティブ USB もこの PC に接続した状態で）。BLE は remkm.cli pair 済みで --port ble
sg input -c ".venv/bin/python -I host/tests/e2e.py"
sg input -c ".venv/bin/python -I host/tests/e2e.py --port ble"
# ESP32 を 2 台つないでいるときは、ネイティブ USB もつないだ方の COM を --uart で（BLE は --port ble:ADDR）
sg input -c ".venv/bin/python -I host/tests/e2e.py --uart /dev/serial/by-id/usb-1a86_..."

# 手元アプリ / CLI
cd host && sg input -c "../.venv/bin/python -m remkm.agent"
cd host && ../.venv/bin/python -m remkm.cli ping
```

`sg input -c` はユーザーが input グループに入っているが現セッションに未反映のときの回避策（再ログイン後は不要）。

## 作業上の決まり

- コミットは main に直接してよい（一人プロジェクト）。手順ごとに E2E が通ってからコミットする
- **プロトコルを変えるときは 3 か所を同時に更新**: `docs/protocol.md`、`firmware/main/proto.h`、`host/remkm/protocol.py`（+ `device.py`）
- **スクリプトとの行プロトコルを変えるときも 3 か所を同時に更新**: `docs/script-protocol.md`、`host/remkm/script.py`（+ 機能側）、
  `host/remkm/windows/clip.ps1`。clip.ps1 は Win11 VM で確かめる
- **書き込み前に手元アプリ（agent / cli）を終了**。COM ポートが競合すると esptool が失敗し、ESP32 が書き込みモードで止まる。
  ユーザーが起動したプロセスは勝手に止めず、終了を頼む
- ファームウェアを変えたら `FW_VERSION`（main.c）を上げ、書き込み後に E2E を回す
- E2E は ESP32 の入力デバイスを EVIOCGRAB で独占して読むので、デスクトップには入力されない。
  独占できないデバイスにはキーを送らない（ユーザーの画面に入力されてしまうため）
- evdev を後からまとめて読むとカーネルのバッファがあふれて取りこぼす。送信と並行して別スレッドで読む（e2e.py の `Collector`）
- 変換ロジックは `translate.py` に置き、`test_translate.py` で単体テストする。クリップボードの状態は `clip.py`（`test_clip.py`）、
  スクリプトとの行プロトコルは `script.py`（`test_script.py`）
- E2E は利用者のクリップボードを触らない（`e2e.py` の `MemBoard`）。リモートのスクリプトは `FakeScript` が CDC の ttyACM 側で代わりをする
  （`EJECT` には udisks の `Drive.Eject` でこの PC から本当に取り出す。`udisksctl power-off` は使わない）
- BLE に関わる変更は E2E を UART と BLE の両方で回す
- BLE のセキュリティ方針（変えるときはユーザーに確認）: ペアリングは UART 経由のみ・パスキーは UART で渡す・
  ボンドは手元 PC 3 台まで（上限なら断り、古いボンドを黙って消さない。fw 0.13.0 から。それまでは 1 台）・
  暗号化は BLE 任せ（フラッシュ暗号化はしない）。盗難時は各手元 PC で unpair して失効させる。
  盗まれた ESP32 の鍵でなりすまされても、偽物はリモート PC につながっていないので打った時点で気付ける
  （漏れうるのは最初の数文字・切り替え時の同期・クリップボード程度）ため、ボンドを複数台にしてよいと判断した（2026-12-06）

## ハードウェア・環境の落とし穴

- ボード: ESP32-S3 N16R8 の DevKitC 互換（Type-C 2 口）。COM 側は CH343（1a86:55d3）、ネイティブ USB は TinyUSB
- **USB-OTG パッドはショートしない**（2 台の PC の VBUS が逆流する）
- **CH343 の自動リセット**: EN = RTS∧¬DTR、IO0 = DTR∧¬RTS。ポートは DTR=1, RTS=1 のまま開く
  （pyserial で False にすると一瞬 EN が L になりリセットされる）。リセットは `remkm.cli reset`
- ポート名は `/dev/serial/by-id/usb-1a86_*` を使う（ttyACM 番号は接続順で変わる）。CH343 が複数あると `--port` なしでは
  動かない（`device._only_port`。取り違えて、fw 0.12.0 の別の台のボンドを全部消したことがある）
- keyd が全キーボードを掴む環境では `/etc/keyd/*.conf` の `[ids]` に `-303a:4a10` `-303a:4a11` `-303a:4a12` を入れる
  （入れないとキーボード E2E ができず、手元アプリで入力ループになる）
- Linux の `udisksctl power-off` は USB ポートごと切断する。リモート側は unmount / eject を使う
- UART の受信はまとめ待ちしない（`uart_read_bytes` を長いタイムアウトで呼ぶと押下と解放が同時に処理され、押下が消える）
- UART の RX FIFO 割り込み閾値は 32 バイトに下げてある（既定 120/128 だと、FAT 処理中に次のフレームが届くと
  HW FIFO があふれる）。リンクは 4 Mbaud、ホストは最大 4 フレームを応答待ちせずに送る
- ESP32 の COM ポート（CH343）を 2 つのプロセスで同時に開かない（受信が両方に分かれてフレームが壊れ、イベントを取りこぼす）。
  `remkm.cli cdc cat` を動かしたまま `cdc send` や `ping` を実行しても同じ
- ホスト側 `serial.read(n)` は n バイトか timeout まで待つ。受信ループは `read(1)` + `in_waiting` で読む
- 圧縮転送（FS_*_Z）は ESP32-S3 ROM の miniz。`tdefl` はスタックを多く使うので link_rx のスタックは 16 KiB
  （6 KiB ではスタックオーバーフローで再起動した）。ROM の tdefl は遅いので、デバイス側の圧縮（pull）は 4 倍以上縮むときだけ
- VID/PID 303A:4A10（KM のみ）/ 303A:4A11（KM+ストレージ）/ 303A:4A12（KM+ストレージ+CDC）は試作用の仮値
- **ESP32-S3 の USB の IN エンドポイントは EP0 を含めて 5 個**（GHWCFG4.INEps=4 を実機で確認）。TinyUSB の
  `ep_in_count = 5` は EP0 を除いた数で 1 つ多く、超えると Linux で `can't set config #1, error -32` になる。
  4A12 は HID を 1 インターフェース（Boot キーボード＋Report ID）にまとめて IN を 4 個に収めている
- esp_tinyusb の文字列ディスクリプタは 8 個まで（超えると `tinyusb_driver_install` が失敗し USB が出てこない）。
  4A12 は絶対ポインタ用の 6 番を CDC の名前に使っている
- TinyUSB の `tud_cdc_n_read` は USB タスク以外から呼ばない（`usbd_defer_func` で USB タスクに回す）。読んだあと次の受信を
  始めるので、USB タスクが ep_buf を FIFO へ写す前に DMA で上書きされ、64 バイトのパケットが消えて次が 2 回届く
- 4A12 の CDC は Linux では `/dev/serial/by-id/usb-remkm_*-if02`（CH343 の `usb-1a86_*` と取り違えない）
- ESP32 は起動しても USB を始めない（proto v8、fw 0.12.0）。手元から `MSC_ENABLE` で始め、構成は上げる方向にだけ変わる
  （`tinyusb_driver_uninstall` → `install` で作り直す。PHY は `usb_km_init` で OTG につないだまま `skip_setup` で渡す）。
  PHY を OTG に切り替えないと、内蔵の USB-Serial-JTAG（303A:1001）がリモートに見えたままになる。E2E は最初にリセットして
  off → on → cdc を試す（`--no-reset` で省く）。`remkm.cli type` などは USB を始めていないと何も届かない
- esp_tinyusb の取り出し処理（`tud_msc_start_stop_cb`）は `auto_mount_off` だと何もしない。トップの `CMakeLists.txt` で
  リンク前に objcopy で弱いシンボルにし、`storage.c` の定義を使っている（TinyUSB 側に弱い既定実装があるので `--wrap` は効かない）
- `sdkconfig.defaults` を変えても、既存の `sdkconfig` にその項目があると反映されない（`sdkconfig` は git 管理外。消して作り直す）。
  アプリ領域は `partitions.csv` で 3 MB（BLE スタック込みで約 680 KB になり、既定の 1 MB では余裕がないため）
- BLE 接続直後に接続間隔・PHY・データ長の変更を同時に要求すると、この PC（Realtek 0bda:4852）との間で
  監視タイムアウトで切れた。暗号化が済んでから接続間隔だけ要求している
- bleak 3.1 の `max_write_without_response_size` は 20 のまま更新されないことがある（BlueZ 側は MTU 517）。
  20 バイトずつ書くと 10 KiB/s まで落ちるので、BlueZ の MTU プロパティを直接読む（`ble._write_size`）
- ペアリングは bleak の `pair()` を使わない（別の D-Bus 接続から呼ぶので、デスクトップのエージェントがダイアログを出す）。
  `ble.pair` は自前のエージェントを登録した同じ接続から `Device1.Pair` を呼ぶ
- BLE は接続間隔 15 ms で、往復約 30 ms・転送約 60 KiB/s が上限（ウィンドウを 8 にしても同じ）
- この PC の KDE Plasma 6.6 + wl-clipboard 2.2.1 では `wl-paste --watch` が使えない（「wlroots data-control が要る」で終わる）。
  単発の `wl-paste` / `wl-copy` は使える。変化の検出は Klipper の D-Bus シグナル `clipboardHistoryUpdated`（1 回の変化で 2 回来る）
- Windows の COM ポート（usbser）は、外れたデバイスを開いたままだと SERIALCOMM に古い登録が残り、`GetPortNames()` に同じ
  COM 名が 2 つ出る（消えたことを名前で検出できない）。`clip.ps1` は `QueryDosDevice` の行き先の変化で検出し、
  `SerialPort.Dispose` が残すハンドルは開いた直後に取り出しておいて自分で閉じる
