# remkm — ESP32-S3 で作る KVM の「KM」

ローカル PC（Linux）のキーボード・マウスで、ESP32-S3 を USB 接続したリモート PC を操作する。
ESP32-S3 はリモート PC からは普通の USB キーボード／マウス／マルチメディアキー／USB ストレージに見える（ドライバ不要・BIOS 可）。

```
[ローカル PC] --COM(CH343, 4Mbps)--> [ESP32-S3] --ネイティブ USB--> [リモート PC]
              --または BLE（無線）-->
  host/remkm (Python)                firmware (ESP-IDF)               HID KBD(Boot) / Mouse / Abs / MSC
```

ローカル PC とは COM（有線）でも BLE（無線）でもつなげる。両方使える場合は COM が優先。

## 構成

| パス | 内容 |
|---|---|
| `docs/protocol.md` | シリアルプロトコル仕様 |
| `docs/TODO.md` | 残作業 |
| `CLAUDE.md` | 開発メモ（コマンド・決まり・落とし穴） |
| `firmware/` | ESP-IDF v6.1 ファームウェア（esp_tinyusb） |
| `host/remkm/agent.py` | 手元アプリ（入力の横取り・転送・ホットキー切替） |
| `host/remkm/cli.py` | 確認用 CLI（ping / 文字入力 / ストレージ操作 等） |
| `host/tests/` | 単体テスト（pytest）と実機 E2E テスト |

## ファームウェア

```sh
. ~/esp/esp-idf/export.sh
cd firmware
idf.py build
idf.py -p /dev/serial/by-id/usb-1a86_USB_Single_Serial_*-if00 -b 921600 flash
```

書き込み前に手元アプリ（remkm.agent / cli）を終了しておくこと（COM ポートが競合して書き込みモードで止まる）。

### 状態 LED

基板の RGB LED（WS2812）で状態を表示する。GPIO は `idf.py menuconfig` の remkm → LED の GPIO（既定 48。DevKitC-1 v1.1 は 38）。

| 表示 | 意味 |
|---|---|
| 緑 / 青 | ローカルを操作中 / リモートを操作中 |
| 黄 | 手元アプリが動いていない |
| 赤 | リモート PC と USB がつながっていない |
| 点滅 | ストレージの読み書き中（切り替えない方がよい） |
| ゆっくり明滅 | リモート PC がスリープ中 |
| 赤が一瞬 | シリアル / BLE の受信エラー |
| 紫の点滅 | BLE のペアリング受付中（`remkm.cli pair` の実行中） |

`python -m remkm.cli focus local|remote|none` で色を確認できる。

## 手元アプリ

```sh
python3 -m venv .venv && .venv/bin/pip install -r host/requirements.txt -r host/requirements-dev.txt
cd host
../.venv/bin/python -m remkm.agent           # input グループ反映前は: sg input -c "..."
```

- **右 Ctrl をダブルタップ**でリモート ⇔ ローカル切替（`--hotkey scrolllock` 等で変更可）
- リモート中はキーボード・マウス・タッチパッドを独占（ローカルには入力されない）
- アプリ終了・ESP32 切断時は自動でローカルに戻り、リモート側のキーも全解放
- **文字列の送信**: ローカルモード中に手元アプリの端末へ 1 行打って Enter すると、その文字列をリモートにキー入力する。
  行末の Enter は送らず、空行の Enter で Enter を送る。リモートのキー配列は `--remote-layout jis|us`（既定 jis）。
  打てるのは ASCII の印字可能文字とタブのみで、日本語などを含む行は送らない。
  リモート側の IME がオンだとかなに変換されるので、オフにしておく
- タッチパッド: 1 本指移動、2 本指スクロール（`--no-natural-scroll` で従来方向）、押し込みクリック（2 本指で右クリック）。タップクリックは未対応
- TrackPoint: 中ボタン＋移動でスクロール、動かさずに離すと中クリック（`--stick-scroll-units` で速さ、`--no-button-scroll` で無効）
- マルチメディアキー（音量・ミュート・再生/停止・曲送り・明るさ 等）は HID Consumer Control として送る。
  明るさキーの Video Bus もリモート中は独占する。電源/スリープキーを持つデバイス（ThinkPad Extra Buttons 等）は対象外
- マイクミュート / 表示切替キーは HID に OS 共通のキーが無いため `--remote-os` で送り方を選ぶ:
  `native`（既定: HID System Control 0xA9 / 0xB5 のまま。Linux で動作確認済み）、`windows`（Win+Alt+K / Win+P）、`linux`（F20 / Super+P）

## BLE（無線）で使う

最初に一度だけ、ESP32 の COM 側を手元 PC に USB でつないでペアリングする。

```sh
cd host
../.venv/bin/python -m remkm.cli pair      # COM 経由でパスキーを受け取り、BLE で自動入力してペアリング
```

その後は COM 側の USB を外せば、手元アプリ・CLI は自動で BLE を使う（`--port ble` で明示もできる）。
ESP32 の電源はリモート PC 側の USB から取れる。

- **ペアリングは COM（有線）経由でしかできない**。パスキーは毎回乱数で、ケーブルの中だけで受け渡す。
  ESP32 が受け付けるのは `pair` 実行後の 60 秒だけで、それ以外はボンド済みでない相手との接続をすぐ切る
- ボンドは 1 台だけ。`pair` し直すと前の相手は無効になる
- 暗号化は BLE（LE Secure Connections）に任せている。ESP32 のフラッシュは暗号化していない
- **ESP32 を紛失・盗難したら** `python -m remkm.cli unpair` を実行する（手元 PC のボンドを消すので、以後つながらない。
  COM がつながっていれば ESP32 側のボンドも消す）
- 手元アプリは BLE で接続するたびに通知を出す
- COM で手元アプリ・CLI が動いている間（最後の通信から 3 秒）は、BLE からの操作を受け付けない（COM 優先）
- 遅延は往復約 30 ms（COM は 1 ms 未満）。ファイル転送は約 60 KiB/s（圧縮が効くデータはそれ以上）
- `python -m remkm.cli ble` で状態（接続・暗号化・ボンド数・接続間隔 等）を表示

## ストレージ（コピペ代わりのファイル受け渡し）

PSRAM 上の 4 MiB RAM ディスク（電源断で消える）。リモート PC と ESP32 のどちらか一方だけが使える。

ESP32 の起動直後は media local（リモートからはドライブが見えない）。起動直後の RAM ディスクは空で、
そこにリモートが書いた内容は手元に控えがないまま電源断で消えるため、手元アプリが同期してから見せる。

### 手元アプリでの自動同期（ストレージ有効時の既定）

ストレージ（`msc on`）が有効なら、手元アプリはストレージをキーボードの操作先に合わせて切り替え、
手元ディレクトリ `~/remkm-storage`（`--sync-dir` / `$REMKM_DIR` で変更）と同期する。

- **ローカルへ戻る**とき: media local にして同期 → リモートで置いたファイルが手元に来る
- **リモートへ移る**とき: 同期してから media remote → 手元で置いたファイルがリモートのドライブに見える
- 削除も反映する（前回同期時の一覧 `.remkm-sync.json` と比べる）。両側で同じファイルを変更していたら、
  直前まで操作していた側を採用し、もう一方を `名前 (conflict 日時).拡張子` として両側に残す
- ESP32 のリセットでストレージが空になった場合（印ファイル `.remkm-id` が無い）は削除を反映せず、手元の内容を書き戻す
- 対象はルート直下のファイルだけ。サブディレクトリと FAT に置けない名前（`?*:<>|"\` 等）は対象外
- 差分同期: 前回同期時からサイズ・更新日時が変わっていないファイルは読まない。転送は読み約 380 KiB/s、
  書き約 260 KiB/s（4 MiB 全部で 11〜16 秒程度）。圧縮が効くファイルは圧縮して送る
  （書き: ソース約 440 KiB/s・ログ約 1.8 MiB/s、読み: ログ約 1 MiB/s）。同期は別スレッドなので、その間もキー入力は使える
- 更新日時も引き継ぐ（手元 → ストレージは FAT の日時に、ストレージ → 手元はファイルの mtime に）。
  FAT はローカル時刻で記録するので、リモート PC も同じタイムゾーンである前提
- ローカル操作中はリモートからドライブが見えない。リモートでドライブを使い続けたいときは `--no-sync`
  （その場合 media は自分で `remkm.cli media remote` に切り替える）
- **手元アプリの終了時**は最終同期してから `--on-exit` に従う
  - `local`（既定）: media local で終わる。手元アプリが止まっている間は誰も同期しないので、
    「リモートから見えている中身は手元にも控えがある」状態を保つためリモートには見せない
  - `remote`: 同期してから media remote（終了後もリモートでドライブを使う）
  - `keep`: 同期せず、media も今のまま（以前の動作）
  - SIGKILL・スリープ・切断などで終了処理が動かなかった場合も、リモートが書いた内容は RAM ディスクに残り、
    電源が切れなければ次回起動時の同期で手元に来る
- リモート側の書き込みキャッシュに注意: ローカルへ戻る前にリモートで保存を終え、できれば「取り出し」する
  （Linux のリモートでは未書き込みデータが失われることがある）
- リモートでクリップボード共有のスクリプトが動いていれば（USB 構成 `cdc`）、ローカルへ戻る前（終了時の `local` も）に
  手元アプリがスクリプトに取り出しを頼み、取り出せてから同期する。ファイルを開いている等で取り出せなければ、
  ストレージはリモートに見せたまま同期せずに通知する（閉じてから切り替え直す）。スクリプトが 10 秒応答しなければ、
  スクリプトがないときと同じく ESP32 側で強制的に local にする

手元アプリを使わず `remkm.cli` だけで使うときは、ESP32 の起動のたびに `media remote` が必要。

```sh
python -m remkm.cli media local      # ESP32 側で使う（リモートからは「メディアなし」。起動直後はこの状態）
python -m remkm.cli put app.log      # ローカル → ディスク
python -m remkm.cli media remote     # リモート PC に USB ドライブとして提示
# リモートで「取り出し」すると自動で local に戻る（fw 0.9.1 以降）
python -m remkm.cli get from_remote.log
python -m remkm.cli ls               # サイズ・更新日時・名前
python -m remkm.cli pull [DIR]       # 全ファイルを DIR（既定 ~/remkm-storage、$REMKM_DIR で変更）へ上書きコピー。
                                     # 一時的に media local にし、終わったら元が remote なら戻す（--keep-local で戻さない）
python -m remkm.cli msc off|on|cdc   # USB 構成: off=KM のみ / on=KM+ストレージ / cdc=KM+ストレージ+仮想シリアル
                                     # （NVS に保存。USB 再接続、PID が変わる）
```

## 仮想シリアル（CDC、クリップボード共有の準備）

`msc cdc` にすると、リモート PC に仮想シリアル（CDC-ACM）が現れる（Windows 10 以降は標準ドライバで COM ポート、
Linux は `/dev/ttyACM*`）。ESP32 はバイト列を手元 PC との間で中継するだけで、中身は解釈しない
（クリップボードの形式は手元アプリとリモートのスクリプトで決める。docs/design-clipboard.md）。

```sh
python -m remkm.cli msc cdc          # CDC 付きの構成にする（303A:4A12）
python -m remkm.cli cdc send "text"  # リモートへ送る（省略時は標準入力）。リモートでポートが開かれていないとエラー
python -m remkm.cli cdc cat          # リモートから届いたものを表示し続ける（ポートの開閉も表示）
```

- CDC 付きの構成では、HID（キーボード・マウス・Consumer・System・絶対ポインタ）を 1 つのインターフェースにまとめている
  （ESP32-S3 の USB は IN エンドポイントが EP0 を含めて 5 個までのため）。BIOS などがブートプロトコルにしたときは
  キーボードだけが使える

### クリップボード共有（手元アプリ）

USB 構成が `cdc` で、リモートでスクリプトが CDC を開いているとき、手元アプリがクリップボードのテキストを共有する。

リモート（Windows）側: 手元アプリが同期のときにストレージへ `remkm.cmd` と `clip.ps1` を置く
（ソースは `host/remkm/windows/`。USB 構成が `cdc` のときだけ置き、それ以外では消す。同期の対象外で手元ディレクトリには来ない。
内容が違えば上書きする）。リモートでストレージの `remkm.cmd` をダブルクリックすると、`clip.ps1` が最小化した
PowerShell のウィンドウで動き始める（インストール・管理者権限は不要。ウィンドウを閉じれば止まる）。

- 二重起動しない。ESP32 のリセット・抜き差しで COM ポートが消えても、現れれば自動でつなぎ直す
- 作業ディレクトリを %TEMP% にするので、動かしたままストレージを取り出せる
- 手元アプリがローカルへ戻るとき `EJECT` を受けてドライブを取り出す（ファイルを開いていれば `EJECT_FAIL`、
  ドライブが見えていなければ `EJECT_NONE` を返し、手元アプリは待たずに切り替える）

- `--clip manual`（既定）: ホットキーのときだけ
  - **右 Ctrl を 3 回タップ**: 切り替えて、今まで操作していた側のクリップボードを切り替え先へ持っていく
    （2 回目のタップで切り替わり、3 回目で送る。2 回だけなら切り替えるだけ。3 回目の右 Ctrl は切り替え先に届く）
  - **右 Ctrl＋右 Alt＋C**: 切り替えずに、手元のクリップボードをリモートへ（`--clip-push-key`）
  - **右 Ctrl＋右 Alt＋V**: 切り替えずに、リモートのクリップボードを手元へ（`--clip-pull-key`）
  - キーは evdev の名前を `+` でつなぐ（例: `rightctrl+rightshift+c`）。リモート操作中は C / V をリモートへ送らない。
    ローカル操作中は手元のアプリにも Ctrl+Alt+C / V が届く（入力を独占していないため）
- `--clip auto`: どちらかでコピーするたびに相手にも入る。パスワードマネージャーの印（`x-kde-passwordManagerHint`）が
  付いたコピーは送らない。同じ内容は送り返さない
- `--clip off`: 使わない
- 手元のクリップボードは wl-clipboard（Wayland）か xclip（X11）を使う。無ければ共有しない。
  auto の変化の検出は `wl-paste --watch`（wlroots の data-control が要る）、使えなければ KDE の Klipper の
  D-Bus シグナル、X11 は 0.5 秒ごとの読み出し。どれも使えなければ手元 → リモートはホットキーでだけ送る
- テキストだけ（UTF-8 で 1 MiB まで）。改行は LF にそろえて送る

## テスト

```sh
cd host && ../.venv/bin/python -m pytest -q tests/test_*.py
# 実機（ネイティブ USB もこの PC に接続した状態）
sg input -c ".venv/bin/python -I host/tests/e2e.py"              # COM 経由
sg input -c ".venv/bin/python -I host/tests/e2e.py --port ble"   # BLE 経由（pair 済みで）
```

## 注意

- ボードの USB-OTG パッドはショートしないこと（2 台の PC の VBUS が逆流する）
- CH343 のポートは DTR=1, RTS=1 のまま開く（変えると ESP32 がリセットされる）。`python -m remkm.cli reset` でリセット
- keyd 使用時は `/etc/keyd/*.conf` の `[ids]` に `-303a:4a10` `-303a:4a11` `-303a:4a12` を入れて ESP32 を除外する
- Linux の `udisksctl power-off` は USB ポートごと切るので、リモート側では unmount / eject を使う
- VID/PID（303A:4A10 / 4A11 / 4A12）は試作用の仮値
