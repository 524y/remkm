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

### 3. 手元アプリを起動する

```sh
python3 -m venv .venv && .venv/bin/pip install -r host/requirements.txt
cd host && ../.venv/bin/python -m remkm.agent
```

入力デバイスを読むため、ユーザーが `input` グループに入っている必要がある
（入ったばかりで再ログイン前なら `sg input -c "../.venv/bin/python -m remkm.agent"`）。

## 使い方

### 操作の切り替え

| 操作 | 動作 |
|---|---|
| 右 Ctrl を 2 回タップ | 手元 ⇔ リモートを切り替え |
| 右 Ctrl を 3 回タップ | 切り替えて、元の側のクリップボードを持っていく |
| 右 Ctrl＋右 Alt＋C | 手元のクリップボードをリモートへ（切り替えない） |
| 右 Ctrl＋右 Alt＋V | リモートのクリップボードを手元へ（切り替えない） |

- リモート操作中は手元の入力デバイスを独占する（手元には入力されない）
- アプリの終了や ESP32 の切断時は、自動で手元に戻る
- タッチパッド: 1 本指で移動、2 本指でスクロール、押し込みでクリック（タップは未対応）
- TrackPoint: 中ボタン＋移動でスクロール
- 音量・再生・明るさなどのマルチメディアキーも送れる
- **文字列の送信**: 手元操作中に、手元アプリの端末に 1 行打って Enter するとリモートにキー入力する
  （ASCII のみ。リモートの IME はオフにしておく）

### ファイルの受け渡し（ストレージ）

リモートからは USB メモリに見える。中身は電源を切ると消える RAM ディスクで、手元とリモートが同時には使えない。

手元アプリが切り替えに合わせて `~/remkm-storage` と同期する。

- **リモートへ移るとき**: 手元のファイルを書き込んでから、リモートに見せる
- **手元へ戻るとき**: リモートから外して、リモートで置いたファイルを手元へ持ってくる

削除も反映する。両側で同じファイルを変えていたら、片方を `名前 (conflict 日時).拡張子` として残す。
対象はルート直下のファイルだけ。

リモートで書き込んだら、手元へ戻る前に保存を終え、できれば「取り出し」しておく
（クリップボード共有のスクリプトが動いていれば、手元アプリが自動で取り出す）。

### クリップボード共有（Windows のリモート）

1. USB 構成を CDC 付きにする（手元アプリの既定。`--usb-mode on` などで起動していたら、`--usb-mode cdc` で起動し直す）
2. 同期すると、ストレージに `remkm.cmd` が置かれる。リモートでこれをダブルクリックする
   （インストール・管理者権限は不要。止めるときはウィンドウを閉じる）

既定では上のホットキーのときだけ送る。`--clip auto` でコピーのたびに自動で送る。共有できるのはテキストだけ。
手元の PC には wl-clipboard（Wayland）か xclip（X11）が必要。

### BLE（無線）で使う

COM 側を手元 PC につないだ状態で、一度だけペアリングする。

```sh
cd host && ../.venv/bin/python -m remkm.cli pair
```

あとは COM 側を外せば、手元アプリは自動で BLE を使う（COM がつながっていれば COM を優先）。
ESP32 の電源はリモート PC の USB から取れる。

- ペアリングは COM（有線）経由でしかできない。つながる手元 PC は 1 台だけ
- 遅延は往復約 30 ms、ファイル転送は約 60 KiB/s（COM より遅い）
- **ESP32 をなくしたら** `python -m remkm.cli unpair` を実行する（以後その ESP32 とはつながらない）

## 状態 LED

| 色 | 意味 |
|---|---|
| 緑 / 青 | 手元を操作中 / リモートを操作中 |
| 黄 | 手元アプリが動いていない |
| 赤 | リモート PC と USB がつながっていない |
| 点滅 | ストレージの読み書き中（切り替えない方がよい） |
| ゆっくり明滅 | リモート PC がスリープ中 |
| 紫の点滅 | BLE のペアリング受付中 |

LED の GPIO は既定 48（DevKitC-1 v1.1 は 38。`idf.py menuconfig` の remkm で変更）。

## 主なオプション（`remkm.agent`）

| オプション | 内容 |
|---|---|
| `--hotkey KEY` | 切り替えキー（既定 `rightctrl`。例: `scrolllock`） |
| `--remote-layout jis\|us` | リモートのキー配列（既定 `jis`） |
| `--remote-os native\|windows\|linux` | マイクミュート・画面切替キーの送り方 |
| `--usb-mode off\|on\|cdc` | USB 構成（既定 `cdc`。ESP32 がすでに始めていればそれに合わせ、指定が上のときだけ上げる） |
| `--clip manual\|auto\|off` | クリップボード共有（既定 `manual`） |
| `--sync-dir DIR` | 同期先（既定 `~/remkm-storage`。`$REMKM_DIR` でも可） |
| `--no-sync` | ストレージを同期しない |
| `--on-exit local\|remote\|keep` | 終了時にストレージをどちらに見せるか（既定 `local`） |
| `--port PORT` | 接続先（省略時は COM、なければ BLE。`ble` で BLE を指定） |

すべては `python -m remkm.agent --help`。

## CLI（`remkm.cli`）

手元アプリを使わない確認・操作用。手元アプリと同時には動かさない。

```sh
python -m remkm.cli ping                  # 疎通確認
python -m remkm.cli type "hello"          # 文字列をキー入力
python -m remkm.cli ls                    # ストレージの一覧（put / get / rm / pull も）
python -m remkm.cli media remote          # ストレージをリモートに見せる（local で手元側）
python -m remkm.cli msc cdc               # USB を始める・構成を上げる: off=KM のみ / on=+ストレージ / cdc=+仮想シリアル
python -m remkm.cli ble                   # BLE の状態（pair / unpair でペアリング・解除）
python -m remkm.cli reset                 # ESP32 をリセット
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
- ESP32 は電源を入れても USB を始めず、リモートからは何も見えない。手元アプリが接続したときに `--usb-mode`
  （省略時 cdc）の構成で始める。構成は ESP32 の電源を切るまで保ち、上げる方向（off → on → cdc）にだけ変わる。
  下げるには `remkm.cli reset` してから手元アプリを起動し直す
- VID/PID（303A:4A10〜4A12）は試作用の仮値。303A は Espressif の VID で、PID は割り当てを受けていない。
  USB 構成ごとに別の PID を使っている（Windows が VID/PID ごとに構成を覚えるため）

## 開発者向け

- `docs/protocol.md` — シリアルプロトコル
- `docs/design-clipboard.md` — クリップボード共有の設計
- `docs/TODO.md` — 残作業
- `CLAUDE.md` — ビルド・テストのコマンド、作業上の決まり、ハードウェアの落とし穴

```sh
cd host && ../.venv/bin/python -m pytest -q tests/test_*.py   # 単体テスト（要 requirements-dev.txt）
sg input -c ".venv/bin/python -I host/tests/e2e.py"            # 実機 E2E（リポジトリのルートで）
```
