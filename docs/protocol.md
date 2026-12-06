# remkm プロトコル v9

ローカル PC ⇔ ESP32-S3 の通信仕様。言語非依存。経路は UART0（CH343 経由）と BLE の 2 つで、
どちらも同じフレーム（下記）のバイト列を流す。

手元アプリ（host/remkm）が扱うのは v9（fw 0.13.0）以降。それより古いファームは PING の応答で「書き込み直してください」と出す。
下の各所にある「v1〜v4 での違い」は記録として残している。

## 物理層（UART）

- UART 8N1、**4,000,000 bps**（fw 0.4.0 以前は 2,000,000 bps。手元アプリはその速度を探らない）、フロー制御なし
- ホストは応答を待たずに複数の要求を送ってよい（パイプライン）。デバイスは受信順に処理して応答する。
  未応答の要求の合計は 8 KiB（デバイスの受信バッファ）未満に保つこと（ホスト実装は 4 フレームまで）
- ホストは **DTR=1, RTS=1 のまま変更しない**こと（Linux の open 時の状態）。自動リセット回路は
  EN = RTS∧¬DTR、IO0 = DTR∧¬RTS なので、片方だけ変えるとリセット／ダウンロードモードに入る
- 起動直後に ROM / ブートローダのテキストが流れるが、フレーミングと CRC で捨てられる

## 物理層（BLE）

- ESP32 は BLE ペリフェラル（名前 `remkm`、公開アドレス）。同時接続は 1 つ
- GATT サービス `0ad3108a-1c48-4d1c-bb75-660dfb67a240`
  - RX `…a241`（ホスト → デバイス）: Write Without Response。フレームのバイト列を ATT MTU − 3 バイトずつ書く
  - TX `…a242`（デバイス → ホスト）: Notify。同じく分割されて届く。受信側は 0x00 区切りで組み立て直す
- 読み書きは **暗号化・認証（MITM 保護）・ボンド済み** のリンクでだけ受け付ける（LE Secure Connections）。
  ESP32 はボンド済みの相手が接続すると Security Request を送る。ホストは接続後に TX を読むと暗号化が完了する
- **ペアリング**: UART から `BLE_PAIR` を受けた後の 60 秒だけ受け付ける。ESP32 の IO 能力は DisplayOnly で、
  ホスト（KeyboardDisplay）が `BLE_PAIR` の応答で受け取ったパスキーを入力する（パスキー入力方式）。
  パスキーを使わない方式（Just Works 等）で結ばれたリンクは切断する。受付外は、ボンド済みでない相手との接続をすぐ切る
- **ボンドは 3 台まで**（手元 PC ごとに 1 つ。v9 から。v8 までは 1 台で、`BLE_PAIR` で既存のボンドを消していた）。
  `BLE_PAIR` はボンドを 1 台足す。上限なら `NO_SPACE` で受付を始めない（古いボンドを黙って消さない）。
  外すのは `BLE_UNPAIR`（相手を指定して 1 台ずつ、または全部）
- 同時に接続できるのは 1 台。ペアリング受付中は、ボンド済みの相手の接続もすぐ切る（ペアリングする相手のために枠を空けておく）。
  `BLE_PAIR` を受けたとき BLE で接続中の相手がいれば切断する
- 接続後、ESP32 は接続間隔 7.5〜15 ms・監視タイムアウト 2 s を要求する
- ホストは未応答の要求を最大 4 フレームにする（UART と同じ。ESP32 の受信バッファは 8 KiB）

## 経路の調停（UART 優先）

- UART から有効なフレームを受けてから 3000 ms の間は、BLE からの要求を受け付けない
  （入力系は捨て、応答のある要求には `BUSY`）。`PING` と `BLE_STATUS` はいつでも受け付ける
- `BLE_PAIR` / `BLE_UNPAIR` は BLE から送ると、UART 優先の期間中かどうかに関係なく `DENIED`（v7 から。それより前は期間中なら `BUSY`）
- 入力を受け付ける経路（active link）は、最後に入力系（KBD・MOUSE_REL・MOUSE_ABS・CONSUMER・SYSTEM・FOCUS）か
  RELEASE_ALL を受けた経路。経路が変わるときは全解放する（v7 から。それより前は PING・BLE_STATUS 以外のすべての要求で切り替わった）
- RESP は要求の来た経路へ返す。EVENT_*（EVENT_CDC を含む）は両方へ送る。LOG は UART へはすべて、BLE へは警告（W）とエラー（E）だけ送る
- 知らない種別には `BAD_REQUEST`。payload が下の表より短い要求にも `BAD_REQUEST`（入力系は黙って捨てる）
- ファームでは、種別ごとの扱い（入力系か・どの経路でも受け付けるか・UART のみか・受付先を変えるか・最小の長さ・処理関数）を
  `main.c` の表 `CMDS` にまとめている。種別を足すときはそこに 1 行足す

## フレーミング

```
0x00 COBS( body ) 0x00
body = type:u8  seq:u8  payload[0..1024]  crc16:u16le
```

- COBS でエンコードし、区切りは 0x00。送信側はフレームの**前後**に 0x00 を付ける（直前のゴミと分離するため。空フレームは無視）
- CRC: CRC-16/CCITT-FALSE（poly 0x1021, init 0xFFFF, refin/refout=false, xorout 0）を `type..payload` に対して計算
- CRC 不一致・長さ異常のフレームは黙って捨てる（LOG フレームで警告する）。ホストは応答タイムアウトで再送する
- 整数はすべてリトルエンディアン
- `seq`: ホストが付ける番号。応答（RESP）は同じ seq を返す。入力系メッセージ（KBD/MOUSE）は応答なし

## ホスト → デバイス

| type | 名前 | payload | 応答 |
|---|---|---|---|
| 0x01 | KBD | mods:u8, keys:u8[6]（HID usage, 0=なし） | なし |
| 0x02 | MOUSE_REL | buttons:u8, dx:i16, dy:i16, wheel:i8, pan:i8 | なし |
| 0x03 | MOUSE_ABS | buttons:u8, x:u16, y:u16, wheel:i8, pan:i8（x,y は 0..32767） | なし |
| 0x04 | RELEASE_ALL | なし | RESP |
| 0x05 | PING | なし | RESP + status |
| 0x07 | SYSTEM | usage1:u8, usage2:u8（HID Generic Desktop の System Control。0xA0..0xB7 のみ有効: 0xA9 マイクミュート, 0xB5 表示切替。0=なし） | なし |
| 0x08 | FOCUS | target:u8（0=ローカル操作中, 1=リモート操作中, 2=なし。基板の LED 表示用。手元アプリは 1 秒ごとに送る） | なし |
| 0x06 | CONSUMER | usage1:u16, usage2:u16（HID Consumer Page 0x0C。0=なし。押下中の状態を送る） | なし |
| 0x10 | MSC_ENABLE | mode:u8（USB 構成。0=KM のみ, 1=KM+ストレージ, 2=KM+ストレージ+CDC）。USB を始める・構成を上げる（下記） | RESP + mode:u8 |
| 0x11 | MEDIA | owner:u8（0=local: リモートには「メディアなし」、1=remote: リモートに提示） | RESP |
| 0x20 | FS_LIST | start:u16（省略時 0。何番目のエントリから返すか。ルートのみ） | RESP + entries |
| 0x21 | FS_READ | offset:u32, maxlen:u16, name:utf8 | RESP + data |
| 0x22 | FS_WRITE | offset:u32, name:utf8 の後に 0x00、data（offset=0 で新規作成・切り詰め） | RESP |
| 0x23 | FS_DELETE | name:utf8 | RESP |
| 0x24 | FS_FORMAT | なし | RESP |
| 0x25 | FS_UTIME | mtime:u32, name:utf8（FAT の更新日時を設定。mtime は下記の FAT 日時） | RESP |
| 0x26 | FS_WRITE_Z | offset:u32, rawlen:u16, name:utf8 の後に 0x00、zdata（raw deflate。伸長後 rawlen バイト、最大 8192）。offset=0 で新規作成・切り詰め | RESP |
| 0x27 | FS_READ_Z | offset:u32, rawlen:u16（最大 8192）, name:utf8 | RESP + zread |
| 0x30 | BLE_PAIR | [host_addr:u8[6]]（表記順。渡すとこの識別アドレス以外とのペアリングは取り消す。ボンド済みならそのボンドを消してから受け付ける）。ボンドが上限なら `NO_SPACE`。**UART からのみ** | RESP + passkey:u32, window_s:u8 |
| 0x31 | BLE_UNPAIR | [host_addr:u8[6]]（表記順）。渡すとその相手のボンドを消し、つながっていれば切断する（なければ `NOT_FOUND`）。省くとすべてのボンドを消して切断する。**UART からのみ** | RESP |
| 0x32 | BLE_STATUS | なし | RESP + ble_status |
| 0x40 | CDC_WRITE | data（最大 1024）。リモートの CDC へそのまま送る（v6） | RESP |

FS_* は media owner = local のときのみ受け付ける（remote 中は `BUSY`）。
name は 255 バイトまで。長いと `BAD_REQUEST`（fw 0.10.2 から。それより前は FS_READ / FS_READ_Z / FS_UTIME / FS_DELETE で切り詰めていた）。
起動直後の media owner は local（fw 0.9.0 から。それより前は remote）。リモートに見せるにはホストが MEDIA remote を送る。
BLE_PAIR / BLE_UNPAIR を BLE から送ると `DENIED`。

MSC_ENABLE（v8 から。下の「USB 構成」も参照）:
- 起動直後は USB を始めていない（リモートからは何も見えない）。最初の MSC_ENABLE でその構成の USB を始める
- 構成は**上げる方向にだけ**変わる（0 → 1 → 2）。今より上なら USB を止めて作り直し（リモートでは抜き差しに見える。
  ストレージがリモートに見せてあれば先に local に戻す）、今以下なら何もしない。どちらも応答は `OK` で、data は実際の構成
- 構成は保存しない（ESP32 の電源を切る・リセットするまで保つ）。下げるにはリセットする
- 応答は USB を作り直した後に返す（0.5 秒ほどかかる）
- ストレージ（MSC）を用意できなかったときは KM のみで始める（応答の mode で分かる）
- v7 まで: 値を NVS に保存し、変わるときは ESP32 を再起動して USB を再列挙していた。起動時は NVS の構成（既定 1）で USB を始めていた

CDC_WRITE は、全部を CDC の送信バッファ（4 KiB）に入れられたら `OK`、入らなければ何も入れずに `BUSY`（ホストは少し待って
同じ data を送り直す）。リモートでポートが開かれていない（DTR=0）ときは捨てて `NOT_OPEN`、USB 構成が CDC 付きでなければ `DISABLED`。
順序を保つため、ホストは CDC_WRITE を 1 つずつ応答を待って送る（`BUSY` の再送で順序が入れ替わらないように）。

## デバイス → ホスト

| type | 名前 | payload |
|---|---|---|
| 0x80 | RESP | status:u8, data... |
| 0x81 | EVENT_LED | leds:u8（bit0 NumLock, bit1 CapsLock, bit2 ScrollLock, bit3 Compose, bit4 Kana） |
| 0x82 | LOG | utf8 text |
| 0x83 | EVENT_USB | mounted:u8, suspended:u8 |
| 0x84 | EVENT_MEDIA | owner:u8（0=local, 1=remote）。リモート側の「取り出し」（SCSI START STOP UNIT, LoEj=1）で local に変わった時なども通知（fw 0.9.1 以降。それより前は取り出しを無視していた） |
| 0x85 | EVENT_CDC | data（最大 1024）。リモートが CDC に書いたバイト列（v6） |
| 0x86 | EVENT_CDC_STATE | dtr:u8（1=リモートでポートが開かれている）。変化したときに送る（v6） |

### status コード

| 値 | 意味 |
|---|---|
| 0 | OK |
| 1 | ERR（一般） |
| 2 | BAD_REQUEST |
| 3 | BUSY（media owner が違う等） |
| 4 | NOT_FOUND |
| 5 | NO_SPACE |
| 6 | DISABLED（MSC 無効） |
| 7 | DENIED（この経路からは不可。BLE_PAIR / BLE_UNPAIR を BLE から送った等） |
| 8 | NOT_OPEN（リモートで CDC のポートが開かれていない。v6） |

### PING 応答 data

```
v7〜:  proto_ver:u8  usb_mounted:u8  leds:u8  usb_mode:u8  media_owner:u8  disk_kib:u32  cdc_dtr:u8
       fw_ver_len:u8  fw_ver:utf8[fw_ver_len]  [後に足す項目...]
v6:    proto_ver:u8  usb_mounted:u8  leds:u8  usb_mode:u8  media_owner:u8  disk_kib:u32  cdc_dtr:u8  fw_ver:utf8...
v5 まで: proto_ver:u8  usb_mounted:u8  leds:u8  msc_enabled:u8  media_owner:u8  disk_kib:u32  fw_ver:utf8...
```

- `usb_mode`: 今の USB 構成（MSC_ENABLE の値 0/1/2）。0xFF は USB をまだ始めていない（v8）。
  v5 までの `msc_enabled`（0/1）と同じ位置
- `media_owner`: ストレージがない（USB 構成 0 か未開始）ときは 0（local）。v7 までは 1 を返していた
- `cdc_dtr`: リモートで CDC のポートが開かれている（USB 構成が CDC 付きでなければ 0）。ホストは `proto_ver` で読み分ける
- v7 から `fw_ver` に長さを付けた。**項目を足すときは `fw_ver` の後ろに足す**（前の項目の位置は変えない）。
  ホストは知らない後続のバイトを無視し、応答が短くて無い項目は既定値とみなす。項目を足すだけなら版を上げなくてよい

### FS_LIST 応答 data

```
more:u8  { size:u32  mtime:u32  name_len:u8  name:utf8 }...
```

- 応答に入りきらないときは `more=1`。ホストは `start` を受け取った件数だけ進めて再要求する
- `mtime`（FS_UTIME も同じ）: FAT の日時（タイムゾーンを持たないローカル時刻）を UTC とみなした epoch 秒。
  2 秒単位。ホストは自分のタイムゾーンで実時刻と変換する（リモート PC も同じタイムゾーンである前提）
- v1 との違い: FS_LIST の `more` と `mtime`、FS_UTIME を追加（v2）、FS_WRITE_Z / FS_READ_Z を追加（v3）、FOCUS を追加（v4）、
  BLE 経路と BLE_PAIR / BLE_UNPAIR / BLE_STATUS、status DENIED を追加（v5）、
  CDC（MSC_ENABLE の 2、CDC_WRITE / EVENT_CDC / EVENT_CDC_STATE、status NOT_OPEN、PING の usb_mode / cdc_dtr）を追加（v6）、
  PING の fw_ver に長さを付けて後ろに項目を足せる形に・受付先を切り替える要求を入力系と RELEASE_ALL に限定・
  BLE からの BLE_PAIR / BLE_UNPAIR は常に DENIED（v7）、
  BLE のボンドを 3 台に・BLE_PAIR の NO_SPACE・BLE_UNPAIR の相手指定・BLE_STATUS のボンドの一覧（v9）

### BLE_STATUS 応答 data

```
req_link:u8  active_link:u8  uart_active:u8  connected:u8  secure:u8  bonds:u8  pair_left_s:u8
mtu:u16  conn_itvl:u16  addr_type:u8  addr:u8[6]
max_bonds:u8  peer:u8[6]  n:u8  bonded:u8[6]*n        ← v9 から
```

- `req_link` / `active_link`: 0=UART, 1=BLE。`req_link` はこの要求が届いた経路
- `uart_active`: UART 優先の期間中（BLE からの操作は BUSY）
- `secure`: 暗号化・認証・ボンド済み。`conn_itvl` は 1.25 ms 単位（未接続なら mtu, conn_itvl は 0）
- `addr`: ESP32 の BLE アドレス（表記順）
- `max_bonds`: ボンドできる手元 PC の数。`peer`: 接続中の相手の識別アドレス（未接続なら全 0）。
  `bonded`: ボンド済みの相手の識別アドレス（いずれも表記順）

### FS_READ_Z 応答 data

```
flags:u8  n:u16  data...
```

- `flags` bit0 = 1: `data` は offset から n バイトを raw deflate で圧縮したもの（応答に収まった場合）
- `flags` bit0 = 0: 圧縮しても応答に収まらなかったので、`data` は offset から n バイトの生データ（入るだけ）
- n が要求より短いのはファイル末尾か非圧縮の場合。残りはホストが FS_READ で読む
- 圧縮はデバイスの ROM の deflate で、約 1.3 µs/バイトかかる。ホストは 4 倍以上縮むデータでだけ使う

## 安全機構

- **キープアライブ**: デバイスは最後の有効フレームから 1000 ms 経過すると RELEASE_ALL 相当を実行する。
  ホストはキーやボタンを押している間、200 ms ごとに最新状態（KBD/MOUSE）か PING を送ること。
- 接続断・USB 再列挙時も全解放する。BLE で操作中に BLE が切れたときも全解放する。
- USB を始める前に届いた入力（KBD 等）は捨てる。
- USB を始めるまでネイティブ USB の PHY を OTG 側につないでおく（何もしないと内蔵の USB-Serial-JTAG 303A:1001 が
  リモートに見え、ESP32 の書き換え・フラッシュの読み出しができてしまう）。電源投入・リセット直後のブートローダーの間
  （約 1 秒）だけは JTAG が見える

## 状態 LED

基板の RGB LED（WS2812、GPIO はファームの `CONFIG_REMKM_LED_GPIO`、既定 48）の表示。上ほど優先。

| 表示 | 意味 |
|---|---|
| 白（起動直後 0.3 秒） | 起動した |
| 赤が一瞬 | リンクの受信エラー（CRC 不一致・COBS 異常・長すぎるフレーム） |
| 紫の点滅 | BLE のペアリング受付中 |
| 赤 | リモート PC と USB が未接続（未構成） |
| 黄 | 手元アプリなし（FOCUS=2 か、3 秒間フレームが来ない） |
| 青 / 緑 | リモートを操作中 / ローカルを操作中（FOCUS） |

- ストレージ（MSC・FS_*）の読み書き中は上記の色で点滅する
- リモート PC がサスペンド中は、上記の色でゆっくり明滅する

## USB 構成

起動直後は USB を始めていない。手元アプリが接続したとき MSC_ENABLE で始める（`--usb-mode`、省略時 2=cdc）。
その後は ESP32 の電源を切る・リセットするまで構成を保ち、上げる方向（0 → 1 → 2）にだけ変わる。
手元アプリは、指定を省略したときは ESP32 の今の構成に合わせ、指定が今より上のときだけ上げる。

| モード | VID:PID | インターフェース |
|---|---|---|
| KM のみ | 303A:4A10 | HID キーボード（Boot）/ HID 相対マウス（Report ID 1）+ Consumer Control（Report ID 2）+ System Control（Report ID 3）/ HID 絶対ポインタ |
| KM + ストレージ | 303A:4A11 | 上記 + MSC（PSRAM RAM ディスク） |
| KM + ストレージ + CDC | 303A:4A12 | HID 1 つ（下記）+ MSC + CDC-ACM（IAD 付き。デバイスクラス 0xEF/0x02/0x01） |

PID は試作用の仮値（Espressif VID のテスト用途）。Windows はデバイス構成を VID/PID ごとに覚えるので、構成を変えるときは PID も変える。

ESP32-S3 の USB は IN エンドポイントが EP0 を含めて 5 個までなので、4A12 では HID を 1 つのインターフェース
（Boot キーボードのサブクラス）にまとめ、レポートを Report ID で分ける: 1 相対マウス、2 Consumer Control、3 System Control、
4 絶対ポインタ（アプリケーションコレクションは Pointer）、5 キーボード。ホストがブートプロトコル（SET_PROTOCOL 0）にしたときは
Report ID なしのキーボード（8 バイト）だけを送り、ほかのレポートは捨てる。
インターフェース番号は HID 0、MSC 1、CDC 2（制御）・3（データ）。
