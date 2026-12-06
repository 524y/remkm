# TODO

## 確認待ち

- [ ] Windows 実機での動作確認
  - [ ] キーボード（JIS 配列、変換/無変換/かな）、マウス、絶対ポインタ
  - [ ] マルチメディアキー（Consumer Control）
  - [ ] `--remote-os native`（System Control 0xA9 マイクミュート / 0xB5 表示切替）が効くか。効かなければ既定を `windows` に
  - [x] USB ストレージ: Windows の「取り出し」で自動的に local へ切り替わるか、remote へ戻したときにドライブが再認識されるか
    （fw 0.9.1 で対応。Win11 VM で DeviceIoControl による取り出しで確認。エクスプローラーからの手操作は未確認）
  - [ ] ストレージ ON/OFF（PID 切替）でドライバが正しく割り当たるか
  - [ ] 4A12: HID を 1 インターフェースにまとめた構成でキーボード・マウス・絶対ポインタ・Consumer が使えるか
  - [ ] 手元アプリの自動同期: 切替でドライブが消える/現れるときの挙動、書き込み途中で切り替えた場合
- [ ] BIOS/UEFI 画面でキーボードが使えるか（Boot プロトコル）
- [ ] BLE: CLI を続けて実行すると、ときどき接続直後に TimeoutError / 「BLE が切断されました」になる（2026-12-06。再実行で通る）
  - 手元側のプロセスが異常終了すると BlueZ の接続が残り、ESP32 が広告しないので次の接続が `Device ... was not found` になる。
    `bluetoothctl disconnect <addr>` で回復した。ble.py で接続済みなら切ってからつなぎ直すか検討
- [ ] 手元アプリの連動同期を実際のホットキー操作で確認（E2E は切替をプログラムから呼んでいる）
- [x] 状態 LED の GPIO（既定 48）と色の並び（GRB）、明るさ 2/255 を手元のボードで確認
- [ ] 旧ファーム（2 Mbaud）へのホスト側の自動フォールバック（`Device._probe_baud`）を実機で確認
- [ ] BLE: COM 側を外し、リモート PC の USB 給電だけで手元アプリを BLE で使う（E2E は COM もつないだ状態）
- [ ] BLE: 手元 PC 側だけボンドを消した状態（盗難時の unpair 相当）で再接続が拒否されること
  （デスクトップのエージェントがダイアログを出さないかも確認）
- [ ] BLE: 距離・障害物による切断と再接続、切断時の全解放

## 検討

- [x] 手元アプリ終了時の media の扱い → 同期して local（`--on-exit local|remote|keep`、fw 0.9.0）

## クリップボード共有（設計: docs/design-clipboard.md）

- [x] 手順 1: 起動時はストレージをリモートに見せない（media local で起動）・手元アプリ終了時に同期して local（`--on-exit`）
- [x] 手順 2: CDC-ACM の追加（PID 4A12）と中継フレーム（proto v6、fw 0.10.0）。手元 Linux の ttyACM で E2E
  - [ ] 4A12（HID を 1 インターフェースにまとめた構成）のブートプロトコルで、BIOS/UEFI でキーボードが使えるか
- [ ] 手順 3: 手元アプリのクリップボード共有（`--clip off|manual|auto`、wl-clipboard / xclip）
- [ ] 手順 4: Windows 側のスクリプト（remkm.cmd / clip.ps1）とストレージへの配置。Windows 実機で確認
- [ ] 手順 5: ローカルへ戻る前にリモートで取り出し（EJECT → EVENT_MEDIA を待って同期）
- [ ] 検討: B 方式（ファイルも CDC で同期し、ストレージはスクリプト置き場だけにする）、画像のクリップボード

## 手元アプリ

- [ ] 終了用ホットキー（リモート操作中はキーボードを独占しているので Ctrl+C が効かず、終了は SIGTERM だけ）
- [ ] タッチパッドのタップでクリック
- [ ] 画面端での操作先切替（絶対ポインタを利用）
- [x] リモート中であることの常時表示 → 基板の RGB LED（fw 0.7.0）。トレイアイコンは未
- [ ] リモート側の CapsLock 等の LED 状態をローカルに反映
- [ ] 設定ファイル（ホットキー、速度、remote-os 等）
- [ ] 常駐化（systemd user service）
- [x] ストレージ同期の差分化: FS_LIST に更新日時を追加し、変わったファイルだけ読む
- [x] 転送の高速化: 応答を待たずに複数フレームを送る＋再送、4 Mbaud（読み 120→384、書き 115→266 KiB/s）
- [x] 転送の圧縮: push はホストで deflate → ROM の tinfl で伸長、pull は ROM の tdefl（4 倍以上縮むときだけ。ROM の tdefl が遅いため）
- [ ] ストレージのサブディレクトリ対応（FS_LIST/READ/WRITE がルート直下のみ）

## ファームウェア

- [ ] BLE の高速化: 2M PHY・データ長拡張・接続間隔 7.5 ms（接続直後に同時に要求すると切れたので、時間をずらして試す）
- [ ] 手元アプリ: BLE の接続を別スレッドで行う（接続待ちの間ホットキーが効かない。再試行は 10 秒おき）

- [ ] 高分解能ホイール（Resolution Multiplier）でスクロールを滑らかに
- [ ] MSC の INQUIRY 文字列（現状 esp_tinyusb 固定の "TinyUSB TEST MSC Storage"）
- [ ] 正式な VID/PID の取得

## 将来

- [ ] Windows 版の手元アプリ（Rust 等で作り直し）
- [x] 無線での接続 → BLE（fw 0.8.0、proto v5）。ペアリングは COM 経由のみ
