# CLAUDE.md

ESP32-S3 を USB HID（キーボード/マウス/メディアキー）+ MSC にして、ローカル Linux からリモート PC を操作するプロジェクト。
全体像と使い方は README.md、シリアルプロトコルは docs/protocol.md、残作業は docs/TODO.md。

ユーザーとのやり取り・コメント・ドキュメントは日本語。

## 構成

- `firmware/` — ESP-IDF v6.1 + esp_tinyusb 3.x（C）
  - `main.c` コマンド処理 / `usb_km.c` USB ディスクリプタ・HID 送信（キュー方式）/ `storage.c` PSRAM RAM ディスク MSC
  - `link.c` UART0 フレーム送受信・ESP_LOG を LOG フレームへ / `frame.c` COBS + CRC16
- `host/remkm/` — Python（pyserial, evdev）
  - `agent.py` 手元アプリ（入力の横取り・転送・ホットキー）/ `translate.py` evdev→HID 変換（I/O なしの純粋ロジック）
  - `device.py` シリアル通信 / `protocol.py` フレーミング / `keymap.py` キー対応表 / `cli.py` 確認用 CLI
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

# 実機 E2E（ネイティブ USB もこの PC に接続した状態で）
sg input -c ".venv/bin/python -I host/tests/e2e.py"

# 手元アプリ / CLI
cd host && sg input -c "../.venv/bin/python -m remkm.agent"
cd host && ../.venv/bin/python -m remkm.cli ping
```

`sg input -c` はユーザーが input グループに入っているが現セッションに未反映のときの回避策（再ログイン後は不要）。

## 作業上の決まり

- **プロトコルを変えるときは 3 か所を同時に更新**: `docs/protocol.md`、`firmware/main/proto.h`、`host/remkm/protocol.py`（+ `device.py`）
- **書き込み前に手元アプリ（agent / cli）を終了**。COM ポートが競合すると esptool が失敗し、ESP32 が書き込みモードで止まる。
  ユーザーが起動したプロセスは勝手に止めず、終了を頼む
- ファームウェアを変えたら `FW_VERSION`（main.c）を上げ、書き込み後に E2E を回す
- E2E は ESP32 の入力デバイスを EVIOCGRAB で独占して読むので、デスクトップには入力されない。
  独占できないデバイスにはキーを送らない（ユーザーの画面に入力されてしまうため）
- evdev を後からまとめて読むとカーネルのバッファがあふれて取りこぼす。送信と並行して別スレッドで読む（e2e.py の `Collector`）
- 変換ロジックは `translate.py` に置き、`test_translate.py` で単体テストする

## ハードウェア・環境の落とし穴

- ボード: ESP32-S3 N16R8 の DevKitC 互換（Type-C 2 口）。COM 側は CH343（1a86:55d3）、ネイティブ USB は TinyUSB
- **USB-OTG パッドはショートしない**（2 台の PC の VBUS が逆流する）
- **CH343 の自動リセット**: EN = RTS∧¬DTR、IO0 = DTR∧¬RTS。ポートは DTR=1, RTS=1 のまま開く
  （pyserial で False にすると一瞬 EN が L になりリセットされる）。リセットは `remkm.cli reset`
- ポート名は `/dev/serial/by-id/usb-1a86_*` を使う（ttyACM 番号は接続順で変わる）
- keyd が全キーボードを掴む環境では `/etc/keyd/*.conf` の `[ids]` に `-303a:4a10` `-303a:4a11` を入れる
  （入れないとキーボード E2E ができず、手元アプリで入力ループになる）
- Linux の `udisksctl power-off` は USB ポートごと切断する。リモート側は unmount / eject を使う
- UART の受信はまとめ待ちしない（`uart_read_bytes` を長いタイムアウトで呼ぶと押下と解放が同時に処理され、押下が消える）
- UART の RX FIFO 割り込み閾値は 32 バイトに下げてある（既定 120/128 だと、FAT 処理中に次のフレームが届くと
  HW FIFO があふれる）。リンクは 4 Mbaud、ホストは最大 4 フレームを応答待ちせずに送る
- ホスト側 `serial.read(n)` は n バイトか timeout まで待つ。受信ループは `read(1)` + `in_waiting` で読む
- 圧縮転送（FS_*_Z）は ESP32-S3 ROM の miniz。`tdefl` はスタックを多く使うので link_rx のスタックは 16 KiB
  （6 KiB ではスタックオーバーフローで再起動した）。ROM の tdefl は遅いので、デバイス側の圧縮（pull）は 4 倍以上縮むときだけ
- VID/PID 303A:4A10（KM のみ）/ 303A:4A11（KM+ストレージ）は試作用の仮値
