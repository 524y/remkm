"""BLE 経由の経路（Linux / BlueZ）。docs/protocol.md の「物理層（BLE）」参照。

- 通信は bleak。ESP32 の GATT に UART と同じフレームのバイト列を書き込み、通知で受け取る
- ペアリングは BlueZ の D-Bus API を直接使う（パスキーを自動で渡すエージェントを登録するため。
  bleak の pair() は別の D-Bus 接続から呼ぶので、デスクトップのエージェントがダイアログを出してしまう）

asyncio のイベントループは専用スレッドで回し、Device からは同期的に呼ぶ。
"""

import asyncio
import threading

from dbus_fast import BusType, DBusError, Message, MessageType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import DBusObjectPath, DBusStr, DBusUInt16, DBusUInt32
from dbus_fast.service import ServiceInterface, dbus_method

SERVICE_UUID = "0ad3108a-1c48-4d1c-bb75-660dfb67a240"
RX_UUID = "0ad3108a-1c48-4d1c-bb75-660dfb67a241"  # ホスト → デバイス（Write Without Response）
TX_UUID = "0ad3108a-1c48-4d1c-bb75-660dfb67a242"  # デバイス → ホスト（Notify）

BLUEZ = "org.bluez"
AGENT_PATH = "/jp/remkm/agent"

_loop: asyncio.AbstractEventLoop | None = None
_loop_lock = threading.Lock()


def _get_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name="remkm-ble", daemon=True).start()
        return _loop


def run(coro, timeout: float | None = None):
    """専用スレッドのイベントループでコルーチンを実行し、結果を待つ。"""
    return asyncio.run_coroutine_threadsafe(coro, _get_loop()).result(timeout)


def split_chunks(data: bytes, size: int) -> list[bytes]:
    """1 回の書き込み（ATT の値）に収まる長さに分ける。"""
    size = max(1, size)
    return [data[i:i + size] for i in range(0, len(data), size)]


def norm_addr(addr: str) -> str:
    a = addr.strip().upper().replace("-", ":")
    parts = a.split(":")
    if len(parts) != 6 or not all(len(p) == 2 and all(c in "0123456789ABCDEF" for c in p) for p in parts):
        raise ValueError(f"BLE アドレスの形式が不正: {addr!r}")
    return a


def addr_bytes(addr: str) -> bytes:
    """表記順（MSB が先頭）の 6 バイト。"""
    return bytes.fromhex(norm_addr(addr).replace(":", ""))


class BleTransport:
    """pyserial の Serial の一部（write / read / in_waiting / close）と同じ形の BLE 経路。"""

    def __init__(self, address: str, timeout: float = 0.05, connect_timeout: float = 10.0):
        from bleak import BleakClient

        self.address = norm_addr(address)
        self.port = f"ble:{self.address}"
        self.timeout = timeout
        self._buf = bytearray()
        self._cv = threading.Condition()
        self._closed = False
        self._client = BleakClient(self.address, disconnected_callback=self._on_disconnect,
                                   timeout=connect_timeout)
        self._rx = None
        self.chunk = 20
        try:
            run(self._connect(), timeout=connect_timeout + 15)
        except BaseException:
            self.close()
            raise

    async def _connect(self) -> None:
        await self._client.connect()
        if self._client.services.get_service(SERVICE_UUID) is None:
            raise OSError(f"{self.address} に remkm のサービスがありません")
        self._rx = self._client.services.get_characteristic(RX_UUID)
        # TX は暗号化・認証が必須。読むと BlueZ が保存した鍵で暗号化してから読み直す
        # （ボンドがなければここで失敗する）
        await self._client.read_gatt_char(TX_UUID)
        await self._client.start_notify(TX_UUID, self._on_notify)
        self.chunk = await _write_size(self._rx)

    def _on_notify(self, _char, data: bytearray) -> None:
        with self._cv:
            self._buf += data
            self._cv.notify_all()

    def _on_disconnect(self, _client) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    @property
    def is_connected(self) -> bool:
        return not self._closed

    @property
    def in_waiting(self) -> int:
        return len(self._buf)

    def read(self, n: int = 1) -> bytes:
        with self._cv:
            if not self._buf:
                if self._closed:
                    raise OSError("BLE が切断されました")
                self._cv.wait(self.timeout)
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out

    def write(self, data: bytes) -> int:
        if self._closed:
            raise OSError("BLE が切断されました")
        try:
            run(self._write(bytes(data)), timeout=10)
        except Exception as ex:  # noqa: BLE001  bleak / D-Bus の例外を OSError に揃える
            raise OSError(f"BLE 書き込み失敗: {ex}") from ex
        return len(data)

    async def _write(self, data: bytes) -> None:
        for chunk in split_chunks(data, self.chunk):
            await self._client.write_gatt_char(self._rx, chunk, response=False)

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        try:
            run(self._client.disconnect(), timeout=5)
        except Exception:  # noqa: BLE001
            pass

    link = "ble"


# --- BlueZ（D-Bus） ------------------------------------------------------

async def _write_size(char) -> int:
    """Write Without Response 1 回の最大長（ATT MTU - 3、最大 512）。

    bleak（3.1）の max_write_without_response_size は接続時にキャッシュした値（20）のまま
    更新されないことがあり、20 バイトずつ書くと 1 KiB のフレームに数十回の書き込みが要って
    10 KiB/s 程度まで落ちる。BlueZ の MTU プロパティを直接読む。"""
    size = char.max_write_without_response_size
    try:
        bus = await _system_bus()
        try:
            (v,) = await _call(bus, char.obj[0], "org.freedesktop.DBus.Properties", "Get", "ss",
                               ["org.bluez.GattCharacteristic1", "MTU"], timeout=5)
            size = max(size, v.value - 3)
        finally:
            bus.disconnect()
    except Exception:  # noqa: BLE001  BlueZ 5.62 未満は MTU プロパティがない
        pass
    return max(20, min(512, size))


async def _system_bus() -> MessageBus:
    return await MessageBus(bus_type=BusType.SYSTEM).connect()


async def _call(bus: MessageBus, path: str, interface: str, member: str, signature: str = "", body=None,
                timeout: float = 30.0):
    reply = await asyncio.wait_for(bus.call(Message(destination=BLUEZ, path=path, interface=interface, member=member,
                                                    signature=signature, body=body or [])), timeout)
    if reply.message_type == MessageType.ERROR:
        raise DBusError(reply.error_name, reply.body[0] if reply.body else reply.error_name, reply)
    return reply.body


async def _objects(bus: MessageBus) -> dict:
    (objs,) = await _call(bus, "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
    return objs


def _v(props: dict, key: str, default=None):
    v = props.get(key)
    return v.value if isinstance(v, Variant) else default


async def _adapter(bus: MessageBus) -> tuple[str, str]:
    """(パス, アドレス)。最初のアダプタ。"""
    for path, ifaces in sorted((await _objects(bus)).items()):
        if "org.bluez.Adapter1" in ifaces:
            return path, _v(ifaces["org.bluez.Adapter1"], "Address")
    raise OSError("Bluetooth アダプタが見つかりません")


def _dev_path(adapter_path: str, address: str) -> str:
    return f"{adapter_path}/dev_{norm_addr(address).replace(':', '_')}"


async def _paired() -> list[str]:
    bus = await _system_bus()
    try:
        out = []
        for _path, ifaces in (await _objects(bus)).items():
            d = ifaces.get("org.bluez.Device1")
            if d and _v(d, "Paired") and SERVICE_UUID in (_v(d, "UUIDs") or []):
                out.append(_v(d, "Address"))
        return sorted(out)
    finally:
        bus.disconnect()


def find_paired() -> list[str]:
    """BlueZ にペアリング済みの remkm（サービス UUID で判別）のアドレス。"""
    try:
        return run(_paired(), timeout=10)
    except Exception:  # noqa: BLE001  BlueZ がない環境など
        return []


def adapter_address() -> str:
    async def go():
        bus = await _system_bus()
        try:
            return (await _adapter(bus))[1]
        finally:
            bus.disconnect()

    return run(go(), timeout=10)


async def _remove(bus: MessageBus, adapter_path: str, address: str) -> bool:
    try:
        await _call(bus, adapter_path, "org.bluez.Adapter1", "RemoveDevice", "o", [_dev_path(adapter_path, address)])
        return True
    except DBusError as ex:
        if "DoesNotExist" in str(ex.type) or "UnknownObject" in str(ex.type):
            return False
        raise


def remove(address: str) -> bool:
    """手元 PC 側のボンドを消す（BlueZ からデバイスを削除）。消したら True。"""
    async def go():
        bus = await _system_bus()
        try:
            path, _ = await _adapter(bus)
            return await _remove(bus, path, address)
        finally:
            bus.disconnect()

    return run(go(), timeout=15)


def _rejected(what: str) -> DBusError:
    return DBusError("org.bluez.Error.Rejected", f"remkm: {what} は使わない")


class _PasskeyAgent(ServiceInterface):
    """ESP32 から UART で受け取ったパスキーを入力するだけのエージェント。"""

    def __init__(self, passkey: int, address: str):
        super().__init__("org.bluez.Agent1")
        self.passkey = passkey
        self.suffix = "dev_" + norm_addr(address).replace(":", "_")
        self.used = False

    def passkey_for(self, device: str) -> int:
        if not device.endswith(self.suffix):
            raise _rejected("他の機器とのペアリング")
        self.used = True
        return self.passkey

    @dbus_method()
    def Release(self) -> None:
        pass

    @dbus_method()
    def RequestPasskey(self, device: DBusObjectPath) -> DBusUInt32:
        return self.passkey_for(device)

    @dbus_method()
    def DisplayPasskey(self, device: DBusObjectPath, passkey: DBusUInt32, entered: DBusUInt16) -> None:
        pass

    @dbus_method()
    def RequestPinCode(self, device: DBusObjectPath) -> DBusStr:
        raise _rejected("PIN コード")

    @dbus_method()
    def DisplayPinCode(self, device: DBusObjectPath, pincode: DBusStr) -> None:
        raise _rejected("PIN コード")

    @dbus_method()
    def RequestConfirmation(self, device: DBusObjectPath, passkey: DBusUInt32) -> None:
        raise _rejected("数値比較")

    @dbus_method()
    def RequestAuthorization(self, device: DBusObjectPath) -> None:
        raise _rejected("認証なしのペアリング")

    @dbus_method()
    def AuthorizeService(self, device: DBusObjectPath, uuid: DBusStr) -> None:
        raise _rejected("サービスの認可")

    @dbus_method()
    def Cancel(self) -> None:
        pass


async def _pair(address: str, passkey: int, scan_timeout: float) -> None:
    from bleak import BleakScanner

    bus = await _system_bus()
    agent = _PasskeyAgent(passkey, address)
    try:
        adapter_path, _ = await _adapter(bus)
        await _remove(bus, adapter_path, address)  # 古いボンド（ESP32 側では BLE_PAIR で消えている）
        dev = await BleakScanner.find_device_by_address(address, timeout=scan_timeout)
        if dev is None:
            raise OSError(f"{address} が見つかりません（電源・距離を確認）")
        bus.export(AGENT_PATH, agent)
        # 能力 KeyboardDisplay: ESP32（DisplayOnly）とはパスキー入力方式になる。
        # 既定のエージェントにはしない（Pair を呼んだこの接続のエージェントが使われる）
        await _call(bus, "/org/bluez", "org.bluez.AgentManager1", "RegisterAgent", "os",
                    [AGENT_PATH, "KeyboardDisplay"])
        try:
            dev_path = _dev_path(adapter_path, address)
            await _call(bus, dev_path, "org.bluez.Device1", "Pair", timeout=60)
            if not agent.used:
                raise OSError("パスキーを使わずにペアリングされた（想定外）")
            try:
                await _call(bus, dev_path, "org.bluez.Device1", "Disconnect", timeout=10)
            except DBusError:
                pass
        finally:
            try:
                await _call(bus, "/org/bluez", "org.bluez.AgentManager1", "UnregisterAgent", "o", [AGENT_PATH])
            except DBusError:
                pass
    finally:
        bus.disconnect()


def pair(address: str, passkey: int, scan_timeout: float = 15.0) -> None:
    """パスキー入力方式でペアリングする（ESP32 は BLE_PAIR で受付中であること）。"""
    run(_pair(norm_addr(address), passkey, scan_timeout), timeout=scan_timeout + 90)

