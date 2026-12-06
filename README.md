# remkm — ESP32-S3 で作る KVM の「KM」

手元の Linux PC のキーボード・マウスで、別の PC（リモート）を操作する。
間に ESP32-S3 をはさみ、リモートからは普通の USB キーボード／マウス／USB メモリに見える（ドライバ不要・BIOS でも使える）。

> **試作段階です。** USB の VID/PID（303A:4A10〜4A12）は正式な割り当てを受けていない仮の値です。
> 個人での試用にとどめ、この値のまま配布・販売しないでください。

```
[手元 PC (Linux)] ──COM 有線 or BLE 無線──> [ESP32-S3] ──USB──> [リモート PC]
  host/remkm (Python)                        firmware (ESP-IDF)
```

## できること

- **キーボード・マウス・タッチパッドの転送**: 右 Ctrl のダブルタップで手元 ⇔ リモートを切り替える
- **ファイルの受け渡し**: ESP32 上の 4 MiB の RAM ディスクを、手元のフォルダ `~/remkm-storage` と自動同期
- **クリップボード共有**: テキストを手元 ⇔ リモートでやり取り（リモートは Windows。スクリプトを 1 つ動かす）
- **無線（BLE）接続**: 最初に一度ペアリングすれば、手元 PC とは USB ケーブルなしで使える

## はじめかた

### 1. ファームウェアを書き込む

ESP32 の COM 側（CH343）を手元 PC につなぐ。ESP-IDF v6.1 が必要。

```sh
. ~/esp/esp-idf/export.sh
cd firmware && idf.py build
idf.py -p /dev/serial/by-id/usb-1a86_USB_Single_Serial_*-if00 -b 921600 flash
```

書き込む前に手元アプリ・CLI は終了しておく（ポートが競合すると ESP32 が書き込みモードで止まる）。

### 2. つなぐ

- ESP32 のネイティブ USB 側 → リモート PC
- ESP32 の COM 側 → 手元 PC（BLE で使うなら、ペアリング後は外してよい）

ESP32 は電源を入れただけでは USB を始めないので、この時点ではリモートから何も見えない（LED は赤）。
手元アプリが接続したときに始まる（→ [USB 構成](#usb-構成)）。

### 3. 手元アプリを起動する

```sh
python3 -m venv .venv && .venv/bin/pip install -r host/requirements.txt
cd host && ../.venv/bin/python -m remkm.agent
```

入力デバイスを読むため、ユーザーが `input` グループに入っている必要がある
（入ったばかりで再ログイン前なら `sg input -c "../.venv/bin/python -m remkm.agent"`）。

終了は、手元操作中に端末で Ctrl+C（リモート操作中はキーボードを独占しているので、先に手元へ戻す）か SIGTERM。
ESP32 が抜けても手元アプリは終了せず、つながり直すのを待つ（3 秒ごとに再試行）。

## 使い方

### 操作の切り替え

| 操作 | 動作 |
|---|---|
| 右 Ctrl を 2 回タップ | 手元 ⇔ リモートを切り替え |
| 右 Ctrl を 3 回タップ | 切り替えて、元の側のクリップボードを持っていく |
| 右 Ctrl＋右 Alt＋C | 手元のクリップボードをリモートへ（切り替えない） |
| 右 Ctrl＋右 Alt＋V | リモートのクリップボードを手元へ（切り替えない） |

キーは `--hotkey`・`--clip-push-key`・`--clip-pull-key` で変えられる（タップの間隔は `--hotkey-window`、既定 0.4 秒）。

- リモート操作中は手元の入力デバイスを独占する（手元には入力されない）
- アプリの終了や ESP32 の切断時は、自動で手元に戻る
- タッチパッド: 1 本指で移動、2 本指でスクロール（ナチュラルスクロール）、押し込みでクリック（タップは未対応）
- TrackPoint: 中ボタン＋移動でスクロール
- 音量・再生・明るさなどのマルチメディアキーも送れる。マイクミュート・画面切替キーは `--remote-os` で送り方を選ぶ
- **文字列の送信**: 手元操作中に、手元アプリの端末に 1 行打って Enter するとリモートにキー入力する
  （行末の Enter は送らない。空行で Enter だけ送る。ASCII のみで、リモートのキー配列を `--remote-layout` で合わせる。
  リモートの IME はオフにしておく）

### ファイルの受け渡し（ストレージ）

リモートからは USB メモリに見える。中身は電源を切ると消える RAM ディスクで、手元とリモートが同時には使えない。

手元アプリが切り替えに合わせて `~/remkm-storage` と同期する。

- **リモートへ移るとき**: 手元のファイルを書き込んでから、リモートに見せる
- **手元へ戻るとき**: リモートから外して、リモートで置いたファイルを手元へ持ってくる

削除も反映する。両側で同じファイルを変えていたら、片方を `名前 (conflict 日時).拡張子` として残す。
対象はルート直下のファイルだけ。

リモートで書き込んだら、手元へ戻る前に保存を終え、できれば「取り出し」しておく。
リモートでスクリプト（→ [クリップボード共有](#クリップボード共有windows-のリモート)）が動いていれば、手元へ戻るときに
手元アプリが自動で取り出す（`--clip off` でも行う）。ファイルを開いているなどで取り出せなかったときは、
ストレージをリモートに見せたまま同期せず、通知を出す。

終了時は最後に同期してから `--on-exit` に従う（既定 `local`: リモートからは見えなくなる）。
切り替えに合わせず手で操作するなら `--no-sync` で起動し、`remkm.cli media` / `pull` を使う。

### クリップボード共有（Windows のリモート）

1. USB 構成を `cdc` にする（手元アプリの既定。`--usb-mode on` などで起動していたら、`--usb-mode cdc` で起動し直せば上がる）
2. 同期すると、ストレージに `remkm.cmd` と `clip.ps1` が置かれる。リモートで `remkm.cmd` をダブルクリックする
   （インストール・管理者権限は不要。止めるときはウィンドウを閉じる）。ESP32 を抜き差ししても、動いたままなら自動でつながり直す

`--clip` で共有のしかたを選ぶ。

| `--clip` | 動作 |
|---|---|
| `manual`（既定） | 上のホットキー（3 回タップ、右 Ctrl＋右 Alt＋C / V）のときだけ送る |
| `auto` | どちらかでコピーするたびに相手にも入れる（パスワードマネージャーからのコピーは送らない） |
| `off` | 使わない（スクリプトによる取り出しは行う） |

- 共有できるのはテキストだけ（UTF-8 で 1 MiB まで）
- 手元の PC には wl-clipboard（Wayland）か xclip（X11）が必要
- スクリプトは USB 構成が `cdc` のときだけ置く。手元の同期フォルダには持ってこない

### BLE（無線）で使う

COM 側を手元 PC につないだ状態で、手元 PC ごとに一度だけペアリングする。

```sh
cd host && ../.venv/bin/python -m remkm.cli pair
```

ESP32 が紫に点滅してペアリングを受け付け、パスキーは COM 経由で受け取って自動で入力する（画面での操作は不要）。

あとは COM 側を外せば、手元アプリは自動で BLE を使う（つなぐたびに COM を探し、あれば COM を優先）。
ESP32 の電源はリモート PC の USB から取れる。BLE だけを使うなら `--port ble`（複数あるときは `--port ble:AA:BB:...`）。

- ペアリングは COM（有線）経由でしかできない
- 手元 PC は 3 台までペアリングしておける（上限なら `pair` が断るので、使わない PC を外す）。
  同時につながるのは 1 台だけなので、手元アプリは使う PC でだけ動かす（ほかの PC の手元アプリはつながるのを待ち続ける）
- 手元 PC を替えると、ストレージの同期は削除を反映しない和集合になり、それぞれの PC の `~/remkm-storage` の中身が混ざる
- 遅延は往復約 30 ms、ファイル転送は約 60 KiB/s（COM より遅い）
- 状態とペアリング済みの PC は `remkm.cli ble` で確かめられる
- 使わなくなった手元 PC は、その PC で `remkm.cli unpair` を実行して外す（COM がつながっていれば ESP32 側からも消す）。
  その PC が手元にないときは、別の PC から COM 経由で `remkm.cli unpair ADDR`（ADDR はその PC の BLE アドレス）。
  ESP32 を手放す・なくしたときも各 PC で `unpair` しておく（ESP32 に残る鍵は暗号化していないため）

## 状態 LED

| 色 | 意味 |
|---|---|
| 白 | 起動直後 |
| 緑 / 青 | 手元を操作中 / リモートを操作中 |
| 黄 | 手元アプリが動いていない（つながっていない） |
| 赤 | リモート PC と USB がつながっていない（USB をまだ始めていないときも） |
| 赤が一瞬 | 手元からのフレームが壊れていた |
| 速い点滅 | ストレージの読み書き中（切り替えない方がよい） |
| ゆっくり明滅 | リモート PC がスリープ中 |
| 紫の点滅 | BLE のペアリング受付中 |

LED の GPIO は既定 48（DevKitC-1 v1.1 は 38。`idf.py menuconfig` の remkm で変更）。

## USB 構成

リモートからの見え方は 3 段階あり、手元アプリの `--usb-mode`（既定 `cdc`）か `remkm.cli msc` で選ぶ。

| 構成 | リモートから見えるもの | PID | 使える機能 |
|---|---|---|---|
| `off` | キーボード・マウス | 4A10 | 入力の転送 |
| `on` | ＋USB メモリ | 4A11 | ＋ファイルの受け渡し |
| `cdc` | ＋仮想シリアル（COM ポート） | 4A12 | ＋クリップボード共有・自動の取り出し |

- ESP32 は電源を入れても USB を始めない。手元アプリが最初に接続したときに、指定の構成で始める
- 構成は ESP32 の電源を切るまで保ち、上げる方向（off → on → cdc）にだけ変わる。手元アプリを起動し直したときは、
  ESP32 の今の構成に合わせ、指定の方が上のときだけ上げる（リモートからはいったん外れてつながり直す）
- 下げるには `remkm.cli reset` してから手元アプリを起動し直す
- 構成ごとに別の PID を使っている（Windows が VID/PID ごとに構成を覚えるため）

## 手元アプリのオプション（`remkm.agent`）

| オプション | 内容 |
|---|---|
| `--port PORT` | 接続先（省略時は COM、なければ BLE。`ble` / `ble:AA:BB:CC:DD:EE:FF` で BLE） |
| `--hotkey KEY` | 切り替えキー（evdev 名。既定 `rightctrl`。例: `scrolllock`） |
| `--hotkey-window SEC` | 連続タップとみなす間隔（既定 0.4） |
| `--remote-os native\|windows\|linux` | マイクミュート・画面切替キーの送り方（既定 `native`: HID のまま。`windows`: Win+Alt+K / Win+P、`linux`: F20 / Super+P） |
| `--remote-layout jis\|us` | 端末から文字列を送るときのリモートのキー配列（既定 `jis`） |
| `--touchpad-speed N` | タッチパッドの速さ（既定 2.5） |
| `--no-natural-scroll` | タッチパッドのスクロールを従来の向きにする |
| `--no-button-scroll` | TrackPoint の中ボタンスクロールを使わない |
| `--stick-scroll-units N` | TrackPoint のスクロール 1 段あたりの移動量（既定 12。小さいほど速い） |
| `--only NAME` | この名前の入力デバイスだけ使う（複数指定可） |
| `--usb-mode off\|on\|cdc` | USB 構成（既定 `cdc`。→ [USB 構成](#usb-構成)） |
| `--sync-dir DIR` | 同期先（既定 `~/remkm-storage`。`$REMKM_DIR` でも可） |
| `--no-sync` | ストレージを切り替えに合わせない（手で `remkm.cli media`） |
| `--on-exit local\|remote\|keep` | 終了時のストレージ（既定 `local`: 同期してリモートに見せない。`remote`: 同期して見せる。`keep`: 同期せずそのまま） |
| `--clip manual\|auto\|off` | クリップボード共有（既定 `manual`） |
| `--clip-push-key KEY` / `--clip-pull-key KEY` | 切り替えずにクリップボードを送る・持ってくるキー（evdev 名を `+` でつなぐ。既定 `rightctrl+rightalt+c` / `v`） |
| `-v` | 詳しいログ |

## CLI（`remkm.cli`）

手元アプリを使わない確認・操作用。手元アプリと同時には動かさない（COM ポートを取り合ってフレームが壊れる）。
`--port` は手元アプリと同じ（サブコマンドの前に書く）。ESP32 の COM を 2 台以上つないでいるときは `--port` が必要。

```sh
python -m remkm.cli ping                  # 疎通確認（ファームの版・USB 構成・ストレージの状態など）
python -m remkm.cli msc cdc               # USB を始める・構成を上げる（off / on / cdc）。type などはこの後でないと届かない
python -m remkm.cli type "hello"          # 文字列をキー入力（--layout us|jis、既定 jis）
python -m remkm.cli move 100 0            # マウスを相対移動（abs X Y で絶対位置、click [BUTTON] でクリック）
python -m remkm.cli ls                    # ストレージの一覧
python -m remkm.cli put FILE [NAME]       # ストレージへ書き込む（get NAME [OUT] / rm NAME / format も）
python -m remkm.cli pull [DIR]            # ストレージの全ファイルを DIR へコピー（--keep-local で local のまま）
python -m remkm.cli media remote          # ストレージをリモートに見せる（local で手元側）
python -m remkm.cli focus remote [SEC]    # LED の操作先表示を確かめる（local / remote / none）
python -m remkm.cli cdc cat               # リモートの仮想シリアルから読む（cdc send [TEXT] で送る）
python -m remkm.cli log                   # ESP32 のログを表示（Ctrl+C まで）
python -m remkm.cli pair                  # この PC を BLE でペアリング（COM 経由で）
python -m remkm.cli unpair [ADDR|--all]   # この PC のボンドを消す（ADDR で別の PC、--all で全部。後の 2 つは COM 経由）
python -m remkm.cli ble                   # BLE の状態とペアリング済みの PC
python -m remkm.cli reset                 # ESP32 をリセット（USB は止まり、次の接続で始め直す）
```

## 注意

- ボードの USB-OTG パッドはショートしない（2 台の PC の VBUS がつながってしまう）
- 手元 PC で keyd を使っている場合（keyd の設定はすべて手元 PC 側）
  - 普段の使い方（ESP32 のネイティブ USB はリモート PC）では設定はいらない。手元アプリは keyd の仮想キーボードを読んで独占するので、
    keyd の置き換え（CapsLock→Ctrl など）はリモートにも効く。切り替えのホットキーも置き換え後のキーで判定するので、
    右 Ctrl を置き換えているなら `--hotkey` で別のキーにする。keyd の `command()` などは手元で実行される
  - ネイティブ USB も手元 PC につなぐとき（E2E など）は、`/etc/keyd/*.conf` の `[ids]` に `-303a:4a10` `-303a:4a11` `-303a:4a12` を
    入れて ESP32 を除外する。入れないと、ESP32 が出したキーを keyd が出し直し、それを手元アプリがまた ESP32 に送って入力がループする。
    除外は普段の使い方に影響しないので、入れたままでよい
- リモートが Linux なら、ストレージは `udisksctl power-off` でなく unmount / 取り出しで外す
- 電源投入・リセット直後の約 1 秒（ブートローダーの間）は、リモートに ESP32 内蔵の USB シリアル（303A:1001）が見える
- VID/PID（303A:4A10〜4A12）は試作用の仮値。303A は Espressif の VID で、PID は割り当てを受けていない

## 開発者向け

- `docs/protocol.md` — 手元 PC と ESP32 のシリアルプロトコル
- `docs/script-protocol.md` — 手元アプリとリモートのスクリプト（clip.ps1）の CDC 上の行プロトコル
- `docs/design-clipboard.md` — クリップボード共有・ストレージの扱いの設計
- `docs/review-2026-12.md` — 構造上の課題（2026-12 のレビュー）
- `docs/TODO.md` — 残作業
- `CLAUDE.md` — ビルド・テストのコマンド、作業上の決まり、ハードウェアの落とし穴

```sh
cd host && ../.venv/bin/python -m pytest -q tests/test_*.py   # 単体テスト（要 requirements-dev.txt）
sg input -c ".venv/bin/python -I host/tests/e2e.py"            # 実機 E2E（リポジトリのルートで）
```
