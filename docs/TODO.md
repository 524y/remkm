# TODO

## 確認待ち

- [ ] Windows 実機での動作確認
  - [ ] キーボード（JIS 配列、変換/無変換/かな）、マウス、絶対ポインタ
  - [ ] マルチメディアキー（Consumer Control）
  - [ ] `--remote-os native`（System Control 0xA9 マイクミュート / 0xB5 表示切替）が効くか。効かなければ既定を `windows` に
  - [ ] USB ストレージ: Windows の「取り出し」で自動的に local へ切り替わるか、remote へ戻したときにドライブが再認識されるか
  - [ ] ストレージ ON/OFF（PID 切替）でドライバが正しく割り当たるか
- [ ] BIOS/UEFI 画面でキーボードが使えるか（Boot プロトコル）

## 手元アプリ

- [ ] タッチパッドのタップでクリック
- [ ] 画面端での操作先切替（絶対ポインタを利用）
- [ ] リモート中であることの常時表示（トレイアイコン等）
- [ ] リモート側の CapsLock 等の LED 状態をローカルに反映
- [ ] 設定ファイル（ホットキー、速度、remote-os 等）
- [ ] 常駐化（systemd user service）

## ファームウェア

- [ ] 高分解能ホイール（Resolution Multiplier）でスクロールを滑らかに
- [ ] MSC の INQUIRY 文字列（現状 esp_tinyusb 固定の "TinyUSB TEST MSC Storage"）
- [ ] 正式な VID/PID の取得

## 将来

- [ ] Windows 版の手元アプリ（Rust 等で作り直し）
- [ ] Wi-Fi / ESP-NOW での接続（認証必須）
