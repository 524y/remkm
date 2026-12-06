# remkm: 手元 PC とのクリップボード共有（リモートの Windows 側）
#
# remkm.cmd から起動する（.ps1 を直接開くとメモ帳になるため）。右クリックの「PowerShell で実行」でもよい。
# ESP32 の CDC（COM ポート）を開いて、手元アプリと 1 行 1 メッセージでやり取りする（docs/script-protocol.md）。
#   通信: HELLO <ver> <機能…> / PING / PONG / PART <id> <base64> / END <id> <sum> <名前> [<引数>]（本体付きのメッセージ）
#   クリップボード: CLIP_MODE <manual|auto> / CLIP（本体）/ CLIP_GET
#   取り出し: EJECT / EJECT_FAIL <理由> / EJECT_NONE <理由>
# 本体付きのメッセージは PART に分けて 1 行ずつ送り、その合間に受信を処理する（大きな CLIP の途中でも EJECT に応える）。
# 送る行は ASCII だけ（手元アプリは ASCII でない行を捨てる）。このファイルは BOM 付き UTF-8（Windows PowerShell 5.1 が
# BOM なしを CP932 として読むため）。手元アプリが同期のときにストレージへ置く（host/remkm/winscript.py）。
# ウィンドウを閉じれば止まる。

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $env:TEMP  # ストレージを作業ディレクトリにしない（開いたままだと取り出せない）

$ProtoVer = 2
$Features = 'clip eject'                         # HELLO で知らせる機能
$MaxText = 1MB                                   # クリップボードのテキストは UTF-8 で 1 MiB まで
$Chunk = 6KB                                     # PART 1 行の本体（Base64 にする前）
$MaxLine = 64KB                                  # これより長い行は捨てる
$MaxBody = 4MB                                   # 1 つの本体の上限
$MaxPending = 4                                  # 組み立て途中の本体の数の上限
$PollMs = 500                                    # auto: 自分のクリップボードを見る間隔
$PortPattern = 'USB\VID_303A&PID_4A12&MI_*'      # USB 構成 cdc（KM + ストレージ + CDC）
$Marker = '.remkm-id'                            # 手元アプリがストレージに置く印（ドライブを見分ける）

$mutex = New-Object System.Threading.Mutex($false, 'Local\remkm-clip')
if (-not $mutex.WaitOne(0)) {
    Write-Host 'remkm clip はすでに動いています'
    Start-Sleep -Seconds 2
    exit
}

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;

public static class RemkmEject {
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern SafeFileHandle CreateFile(string name, uint access, uint share, IntPtr sa, uint disposition,
                                            uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool DeviceIoControl(SafeFileHandle h, uint code, byte[] inBuf, int inSize, IntPtr outBuf,
                                       int outSize, out int returned, IntPtr overlapped);

    const uint FSCTL_LOCK_VOLUME = 0x00090018;
    const uint FSCTL_DISMOUNT_VOLUME = 0x00090020;
    const uint IOCTL_STORAGE_MEDIA_REMOVAL = 0x002D4804;
    const uint IOCTL_STORAGE_EJECT_MEDIA = 0x002D4808;

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern int QueryDosDevice(string name, System.Text.StringBuilder target, int max);

    // "COM3" → "\Device\USBSER000"（無ければ null）。抜き差しすると同じ COM 名で別のデバイスになる
    public static string DosTarget(string name) {
        System.Text.StringBuilder sb = new System.Text.StringBuilder(1024);
        return QueryDosDevice(name, sb, sb.Capacity) == 0 ? null : sb.ToString();
    }

    static bool Ioctl(SafeFileHandle h, uint code, byte[] inBuf) {
        int n;
        return DeviceIoControl(h, code, inBuf, inBuf == null ? 0 : inBuf.Length, IntPtr.Zero, 0, out n, IntPtr.Zero);
    }

    // drive は "E:"。取り出せたら null、できなければ理由（ASCII）。
    public static string Eject(string drive) {
        using (SafeFileHandle h = CreateFile(@"\\.\" + drive, 0xC0000000, 3, IntPtr.Zero, 3, 0, IntPtr.Zero)) {
            if (h.IsInvalid) return "cannot open " + drive + " (error " + Marshal.GetLastWin32Error() + ")";
            int err = 0;
            bool locked = false;
            for (int i = 0; i < 10 && !locked; i++) {
                locked = Ioctl(h, FSCTL_LOCK_VOLUME, null);
                if (!locked) { err = Marshal.GetLastWin32Error(); Thread.Sleep(100); }
            }
            if (!locked) return drive + " is in use (a file or folder on it is open; error " + err + ")";
            if (!Ioctl(h, FSCTL_DISMOUNT_VOLUME, null))
                return "dismount failed (error " + Marshal.GetLastWin32Error() + ")";
            Ioctl(h, IOCTL_STORAGE_MEDIA_REMOVAL, new byte[] { 0 });  // PreventMediaRemoval = FALSE
            if (!Ioctl(h, IOCTL_STORAGE_EJECT_MEDIA, null))
                return "eject failed (error " + Marshal.GetLastWin32Error() + ")";
            return null;
        }
    }
}
'@

$utf8 = New-Object System.Text.UTF8Encoding($false)
$sha = [System.Security.Cryptography.SHA256]::Create()

function Write-Status([string]$msg) {
    $Host.UI.RawUI.WindowTitle = "remkm clip - $msg"
    Write-Host ('{0:HH:mm:ss} {1}' -f (Get-Date), $msg)
}

function Get-Sum([byte[]]$data) {
    $h = $sha.ComputeHash($data)
    return -join ($h[0..7] | ForEach-Object { $_.ToString('x2') })
}

# --- クリップボード ---------------------------------------------------------------
function Get-Text {
    try { $t = Get-Clipboard -Raw } catch { return $null }
    if ($null -eq $t) { return '' }
    return $t.Replace("`r`n", "`n")
}

function Set-Text([string]$text) {
    Set-Clipboard -Value $text.Replace("`n", "`r`n")
}

# --- COM ポートとストレージを探す ---------------------------------------------------
function Find-Port {
    $ents = Get-CimInstance Win32_PnPEntity -Filter "Name LIKE '%(COM%'" |
        Where-Object { $_.PNPDeviceID -like $PortPattern }
    foreach ($e in $ents) {
        if ($e.Name -match '\((COM\d+)\)') { return $Matches[1] }
    }
    return $null
}

function Find-Drive {
    # リムーバブルのうち、手元アプリの印とこのスクリプトがあるもの（remote に戻すとドライブ名が変わりうるので毎回探す）
    foreach ($d in Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=2') {
        $root = $d.DeviceID + '\'
        try {
            if ((Test-Path -LiteralPath ($root + $Marker)) -and (Test-Path -LiteralPath ($root + 'clip.ps1'))) {
                return $d.DeviceID
            }
        } catch { }
    }
    return $null
}

# --- 送受信（docs/script-protocol.md の通信の層） -------------------------------------
function Send-Line([string]$line) {
    $b = [System.Text.Encoding]::ASCII.GetBytes($line + "`n")
    for ($off = 0; $off -lt $b.Length; $off += 4096) {
        $script:port.Write($b, $off, [math]::Min(4096, $b.Length - $off))
    }
}

function Send-Body([string]$cmd, [string]$arg, [byte[]]$body) {
    # 本体付きのメッセージ。行を送信待ちに入れ、メインのループで 1 行ずつ送る（その合間に受信を処理する）
    $id = $script:nextId
    $script:nextId++
    for ($off = 0; $off -lt $body.Length; $off += $Chunk) {
        $n = [math]::Min($Chunk, $body.Length - $off)
        $script:outQ.Enqueue("PART $id " + [Convert]::ToBase64String($body, $off, $n))
    }
    $end = "END $id $(Get-Sum $body) $cmd"
    if ($arg) { $end += " $arg" }
    $script:outQ.Enqueue($end)
}

function Add-Part([string]$rest) {
    $f = $rest.Split(' ', 2)
    $id = $f[0]
    if (-not $id) { return }
    if (-not $script:parts.Contains($id)) {
        while ($script:parts.Count -ge $MaxPending) { $script:parts.RemoveAt(0) }
        $script:parts[$id] = New-Object System.IO.MemoryStream
    }
    $ms = $script:parts[$id]
    if ($null -eq $ms) { return }  # すでに壊れている（END で知らせる）
    try {
        $bytes = [Convert]::FromBase64String($f[1])
    } catch {
        $script:parts[$id] = $null
        return
    }
    if ($ms.Length + $bytes.Length -gt $MaxBody) { $script:parts[$id] = $null; return }
    $ms.Write($bytes, 0, $bytes.Length)
}

function Complete-Body([string]$rest) {
    $f = $rest.Split(' ', 4)
    if ($f.Length -lt 3) { return }
    $id = $f[0]
    $want = $f[1].ToLower()
    $cmd = $f[2]
    $arg = ''
    if ($f.Length -gt 3) { $arg = $f[3] }
    $had = $script:parts.Contains($id)
    $ms = $null
    if ($had) {
        $ms = $script:parts[$id]
        $script:parts.Remove($id)
        if ($null -eq $ms) { Invoke-Message $cmd $arg $null 'broken'; return }
    }
    # 配列を if の値にすると object[] に展開されるので、代入で受ける
    if ($ms) { $body = $ms.ToArray() } else { $body = New-Object byte[] 0 }
    if ((Get-Sum $body) -ne $want) { Invoke-Message $cmd $arg $null 'checksum mismatch'; return }
    Invoke-Message $cmd $arg $body $null
}

function Reset-Session {
    $script:outQ.Clear()
    $script:parts.Clear()
    $script:mode = 'manual'
}

# --- クリップボードの送受信 -----------------------------------------------------------
function Send-Clip([string]$text) {
    $data = $utf8.GetBytes($text)
    if ($data.Length -gt $MaxText) {
        Write-Status "クリップボードが大きすぎるので送りません（$($data.Length) バイト）"
        return
    }
    $sum = Get-Sum $data
    Send-Body 'CLIP' '' $data
    $script:last = $sum
    $script:seen = $sum
    Write-Status "手元へ送ります（$($text.Length) 文字）"
}

function Receive-Clip([byte[]]$data) {
    if ($data.Length -eq 0) { return }
    if ($data.Length -gt $MaxText) { Write-Status '受け取った内容が大きすぎます'; return }
    $text = $utf8.GetString($data).Replace("`r`n", "`n")
    try {
        Set-Text $text
    } catch {
        Write-Status "クリップボードに設定できませんでした: $_"
        return
    }
    $script:last = Get-Sum $data
    $script:seen = $script:last
    Write-Status "手元から受け取りました（$($text.Length) 文字）"
}

function Invoke-Eject {
    $drive = Find-Drive
    if (-not $drive) {
        Send-Line 'EJECT_NONE drive not found'
        Write-Status 'ストレージのドライブが見つかりません（取り出し不要）'
        return
    }
    $why = [RemkmEject]::Eject($drive)
    if ($why) {
        Send-Line "EJECT_FAIL $why"
        Write-Status "$drive を取り出せませんでした: $why"
    } else {
        Write-Status "$drive を取り出しました"
    }
}

function Invoke-Message([string]$cmd, [string]$arg, [byte[]]$body, [string]$err) {
    switch -CaseSensitive ($cmd) {
        'HELLO' {
            Reset-Session
            Send-Line "HELLO $ProtoVer $Features"
            if ($arg.Split(' ')[0] -ne "$ProtoVer") {
                Write-Status "手元アプリの版が違います（$arg、こちら $ProtoVer）"
            }
        }
        'CLIP_MODE' {
            $script:mode = $arg
            if ($arg -eq 'auto') {  # 接続した時点のクリップボードは送らない（変化だけ）
                $t = Get-Text
                $script:seen = if ($t) { Get-Sum $utf8.GetBytes($t) } else { $null }
            }
            Write-Status "手元アプリと接続しました（$arg）"
        }
        'CLIP' {
            if ($err) { Write-Status "受け取った内容が壊れています（$err）" } else { Receive-Clip $body }
        }
        'CLIP_GET' {
            $t = Get-Text
            if ($null -eq $t) { $t = '' }
            Send-Clip $t
        }
        'EJECT' { Invoke-Eject }
        'PING' { Send-Line 'PONG' }
    }
}

function Invoke-Line([string]$line) {
    $f = $line.Split(' ', 2)
    $rest = ''
    if ($f.Length -gt 1) { $rest = $f[1] }
    switch -CaseSensitive ($f[0]) {
        'PART' { Add-Part $rest }
        'END' { Complete-Body $rest }
        default { Invoke-Message $f[0] $rest $null $null }
    }
}

function Read-Port {
    $n = $script:port.BytesToRead
    if ($n -le 0) { return $false }
    $buf = New-Object byte[] $n
    $n = $script:port.Read($buf, 0, $n)
    $start = 0
    while ($start -lt $n) {
        $i = [Array]::IndexOf($buf, [byte]10, $start, $n - $start)
        $end = if ($i -lt 0) { $n } else { $i }
        if (-not $script:skipping) {
            $script:lineBuf.Write($buf, $start, $end - $start)
            if ($script:lineBuf.Length -gt $MaxLine) {
                $script:lineBuf.SetLength(0)
                $script:skipping = $true
            }
        }
        if ($i -lt 0) { break }
        $start = $i + 1
        if ($script:skipping) { $script:skipping = $false; continue }
        $line = [System.Text.Encoding]::ASCII.GetString($script:lineBuf.ToArray()).TrimEnd("`r")
        $script:lineBuf.SetLength(0)
        if ($line) { Invoke-Line $line }
    }
    return $true
}

function Watch-Clipboard {
    $t = Get-Text
    if (-not $t) { return }
    $data = $utf8.GetBytes($t)
    $sum = Get-Sum $data
    if ($sum -eq $script:seen) { return }
    $script:seen = $sum
    if ($sum -ne $script:last) { Send-Clip $t }
}

function Save-PortHandle {
    # 消えたデバイスでは SerialPort の Dispose が途中で例外になり、中のハンドルが閉じられずに残る
    # （SERIALCOMM に古いデバイスの登録が残り続ける）。開いた直後にハンドルを取り出しておき、Close-Port で確実に閉じる
    # （消えた後は IsOpen が false になって BaseStream を取れないことがあるため、開いた直後に取る）
    $script:portHandle = $null
    try {
        $bs = $script:port.BaseStream
        $f = $bs.GetType().GetField('_handle', [System.Reflection.BindingFlags]'NonPublic,Instance')
        if ($f) { $script:portHandle = $f.GetValue($bs) }
        [GC]::SuppressFinalize($bs)  # 後で finalizer が例外を出してプロセスが落ちるのを防ぐ
    } catch { }
}

function Close-Port {
    try { $script:port.Dispose() } catch { }
    $h = $script:portHandle
    if ($h -and -not $h.IsClosed) { try { $h.Close() } catch { } }
    $script:portHandle = $null
}

# --- メイン -------------------------------------------------------------------
Write-Status '起動しました（このウィンドウを閉じると止まります）'
$waiting = $false
while ($true) {
    $name = Find-Port
    if (-not $name) {
        if (-not $waiting) { Write-Status 'ESP32 の COM ポートを待っています'; $waiting = $true }
        Start-Sleep -Seconds 2
        continue
    }
    $waiting = $false
    $script:port = New-Object System.IO.Ports.SerialPort $name, 115200
    $script:portHandle = $null
    $script:port.DtrEnable = $true   # ESP32 は DTR でスクリプトの接続を知る
    $script:port.WriteTimeout = 5000
    $script:lineBuf = New-Object System.IO.MemoryStream
    $script:skipping = $false
    $script:outQ = New-Object 'System.Collections.Generic.Queue[string]'
    $script:parts = New-Object System.Collections.Specialized.OrderedDictionary
    $script:nextId = 1
    $script:mode = 'manual'
    $script:last = $null
    $script:seen = $null
    try {
        $script:port.Open()
        Save-PortHandle
        $target = [RemkmEject]::DosTarget($name)
        Write-Status "$name（$target）を開きました。手元アプリを待っています"
        $nextPoll = [DateTime]::UtcNow
        $nextCheck = [DateTime]::UtcNow.AddSeconds(2)
        while ($true) {
            $busy = Read-Port
            if ($script:outQ.Count -gt 0) {  # 本体付きのメッセージは 1 行ずつ（合間に受信を処理する）
                Send-Line $script:outQ.Dequeue()
                $busy = $true
            }
            if (-not $busy) { Start-Sleep -Milliseconds 20 }
            $now = [DateTime]::UtcNow
            if ($script:mode -eq 'auto' -and $now -ge $nextPoll) {
                Watch-Clipboard
                $nextPoll = $now.AddMilliseconds($PollMs)
            }
            if ($now -ge $nextCheck) {
                # 抜かれても読み書きが例外にならないことがある。開いたままだと GetPortNames() にも古い登録が残るので、
                # COM 名が指すデバイスが開いたときと同じかで確かめる（ESP32 のリセット後は \Device\USBSER001 などに変わる）
                if ($target) {
                    if ([RemkmEject]::DosTarget($name) -ne $target) { throw 'COM ポートが消えました（デバイスが変わった）' }
                } elseif ([System.IO.Ports.SerialPort]::GetPortNames() -notcontains $name) {
                    throw 'COM ポートが消えました'
                }
                $nextCheck = $now.AddSeconds(2)
            }
        }
    } catch {
        Write-Status "切断しました: $_"
    } finally {
        Close-Port
    }
    Start-Sleep -Seconds 1
}
