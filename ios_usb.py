"""USB-only Lockdown and AFC access through libimobiledevice."""

import ctypes as c
import os
import plistlib
import socket
import struct
import sys
import time
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path
from threading import RLock

from device_info import DeviceInfo

MODELS = {
    "iPhone1,1": "iPhone", "iPhone1,2": "iPhone 3G", "iPhone2,1": "iPhone 3GS",
    "iPhone3,1": "iPhone 4", "iPhone3,2": "iPhone 4", "iPhone3,3": "iPhone 4",
    "iPhone4,1": "iPhone 4S", "iPhone5,1": "iPhone 5", "iPhone5,2": "iPhone 5",
    "iPhone5,3": "iPhone 5c", "iPhone5,4": "iPhone 5c", "iPhone6,1": "iPhone 5s",
    "iPhone6,2": "iPhone 5s", "iPod1,1": "iPod touch 1", "iPod2,1": "iPod touch 2",
    "iPod3,1": "iPod touch 3", "iPod4,1": "iPod touch 4", "iPod5,1": "iPod touch 5",
    "iPod7,1": "iPod touch 6", "iPod9,1": "iPod touch 7",
}
LABEL = b"iPodManager"
WSL_PORT = 27319
APPLE_PORT = 27015
_mux_lock = RLock()
Strings = c.POINTER(c.c_char_p)
SERVICE_E_TIMEOUT = -7  # libimobiledevice/service.h


class AirTrafficTransportError(OSError):
    """The connection failed or timed out before a complete protocol response."""


@lru_cache(maxsize=1)
def _libraries():
    if sys.platform != "win32":
        return None
    base = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    folder = base / "bin" / "ios"
    library = folder / "libimobiledevice-1.0.dll"
    if not library.is_file():
        return None
    with os.add_dll_directory(str(folder)):
        return c.CDLL(str(library)), c.CDLL(str(folder / "libplist-2.0.dll"))


def _select_mux(port):
    # libusbmuxd uses the Windows msvcrt environment, separate from Python's UCRT.
    address = f"127.0.0.1:{port}"
    os.environ["USBMUXD_SOCKET_ADDRESS"] = address
    if c.CDLL("msvcrt")._putenv_s(b"USBMUXD_SOCKET_ADDRESS", address.encode()):
        raise OSError("Не удалось настроить подключение к usbmuxd.")


def _check(code, path=""):
    if code == 8:
        raise FileNotFoundError(path)
    if code == 18:
        raise OSError("На устройстве недостаточно свободного места.")
    if code:
        raise OSError(f"Ошибка AFC {code} при обращении к {path or 'устройству'}.")


@contextmanager
def _device(udid):
    lib, _ = _libraries()
    handle = c.c_void_p()
    if lib.idevice_new(c.byref(handle), udid.encode("ascii")):
        raise AirTrafficTransportError("Устройство отключено. Подключите его и нажмите F2.")
    try:
        yield handle
    finally:
        lib.idevice_free(handle)


def _identity(udid):
    lib, plist = _libraries()
    with ExitStack() as stack:
        handle = stack.enter_context(_device(udid))
        client = c.c_void_p()
        status = lib.lockdownd_client_new_with_handshake(handle, c.byref(client), LABEL)
        if status:
            raise OSError(f"Ошибка подключения iOS ({status}). Разблокируйте устройство, "
                          "подтвердите доверие компьютеру и нажмите F2.")
        stack.callback(lib.lockdownd_client_free, client)
        value = c.c_void_p()
        if lib.lockdownd_get_value(client, None, None, c.byref(value)):
            raise OSError("Не удалось прочитать данные устройства iOS.")
        stack.callback(plist.plist_free, value)
        xml = c.c_void_p()
        size = c.c_uint32()
        if plist.plist_to_xml(value, c.byref(xml), c.byref(size)):
            raise OSError("Не удалось разобрать данные устройства iOS.")
        stack.callback(plist.plist_mem_free, xml)
        info = plistlib.loads(c.string_at(xml, size.value))
    product = info.get("ProductType", "")
    if not product.startswith(("iPhone", "iPod")):
        return None
    return DeviceInfo(path="ios://" + udid, ios_udid=udid,
                      ios_version=info.get("ProductVersion", ""),
                      model_family=MODELS.get(product, product), model_number=product,
                      serial=info.get("SerialNumber", ""), ipod_name=info.get("DeviceName", ""),
                      identification_method="lockdown")


def _scan_port(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
    except OSError:
        return []
    libraries = _libraries()
    if not libraries:
        raise OSError("Для работы с iOS установите libimobiledevice через python download_ios.py.")
    lib, _ = libraries
    _select_mux(port)
    devices = Strings()
    count = c.c_int()
    if lib.idevice_get_device_list(c.byref(devices), c.byref(count)):
        raise OSError("Проверьте подключение USB и службу Apple Mobile Device или usbmuxd в WSL.")
    try:
        ids = [devices[i].decode("ascii") for i in range(count.value)]
    finally:
        if devices:
            lib.idevice_device_list_free(devices)
    result = []
    for udid in ids:
        device = _identity(udid)
        if device:
            device.ios_mux_port = port
            result.append(device)
    return result


def scan():
    if sys.platform != "win32":
        return []
    with _mux_lock:
        devices = {}
        errors = []
        for port in (WSL_PORT, APPLE_PORT):
            try:
                for device in _scan_port(port):
                    devices.setdefault(device.ios_udid, device)
            except OSError as exc:
                errors.append(exc)
        if errors and not devices:
            raise errors[0]
        return list(devices.values())


@contextmanager
def connect(device):
    with _mux_lock, _device_on_port(device) as handle:
        lib, _ = _libraries()
        client = c.c_void_p()
        _check(lib.afc_client_start_service(handle, c.byref(client), LABEL))
        try:
            yield AFC(lib, client)
        finally:
            lib.afc_client_free(client)


@contextmanager
def _device_on_port(device):
    _select_mux(device.ios_mux_port)
    with _device(device.ios_udid) as handle:
        yield handle


@contextmanager
def _airtraffic(device):
    """Open the paired device's sync channel without initiating a sync session."""
    lib, _ = _libraries()
    with _mux_lock, ExitStack() as stack:
        handle = stack.enter_context(_device_on_port(device))
        lockdown = c.c_void_p()
        if lib.lockdownd_client_new_with_handshake(handle, c.byref(lockdown), LABEL):
            raise AirTrafficTransportError("Не удалось подключиться к iOS. Разблокируйте устройство.")
        stack.callback(lib.lockdownd_client_free, lockdown)
        service = c.c_void_p()
        status = lib.lockdownd_start_service(lockdown, b"com.apple.atc", c.byref(service))
        if status:
            raise AirTrafficTransportError(f"Служба AirTraffic недоступна на устройстве ({status}).")
        stack.callback(lib.lockdownd_service_descriptor_free, service)
        client = c.c_void_p()
        if lib.service_client_new(handle, service, c.byref(client)):
            raise AirTrafficTransportError("Не удалось открыть канал AirTraffic.")
        stack.callback(lib.service_client_free, client)
        yield lib, client


def _receive(lib, client, size, timeout_ms=60000):
    """Read an exact frame without discarding bytes across temporary timeouts."""
    data = c.create_string_buffer(size)
    position = 0
    deadline = time.monotonic() + timeout_ms / 1000
    while position < size:
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise AirTrafficTransportError(f"Истекло время ожидания AirTraffic ({position}/{size} байт).")
        count = c.c_uint32()
        status = lib.service_receive_with_timeout(client, c.byref(data, position),
                                                  size - position, c.byref(count), min(remaining, 5000))
        if status not in (0, SERVICE_E_TIMEOUT) or (status == 0 and not count.value):
            raise AirTrafficTransportError(f"Неполный ответ AirTraffic ({status}, {position}/{size} байт).")
        position += count.value
    return data.raw


def _sync_status(read):
    """Read only the unsolicited ATC messages. No metadata or files are sent."""
    result = {}
    for _ in range(8):
        length, = struct.unpack("<I", read(4))
        if not 0 < length <= 1024 * 1024:
            raise OSError("Недопустимый размер ответа AirTraffic.")
        try:
            message = plistlib.loads(read(length))
        except (ValueError, TypeError, plistlib.InvalidFileException) as exc:
            raise OSError("Не удалось прочитать ответ AirTraffic.") from exc
        if not isinstance(message, dict) or not isinstance(message.get("Params"), dict):
            raise OSError("Неизвестный формат ответа AirTraffic.")
        params = message["Params"]
        if message.get("Command") == "SyncAllowed":
            result["manual"] = params.get("ManualSync") is True
        elif message.get("Command") == "AssetMetrics":
            music = params.get("Media", {}).get("Music", {})
            result["tracks"] = music.get("_Count")
        elif message.get("Command") == "Capabilities":
            result["version"] = params.get("GrappaSupportInfo", {}).get("protocolVersion")
        if "manual" in result and "tracks" in result:
            return result
    raise OSError("Устройство не сообщило состояние синхронизации.")


def sync_status(device):
    with _airtraffic(device) as (lib, client):
        return _sync_status(lambda size: _receive(lib, client, size))


class AFC:
    def __init__(self, lib, client):
        self.lib = lib
        self.client = client

    def _strings(self, function, *args):
        data = Strings()
        _check(function(self.client, *args, c.byref(data)))
        try:
            values = []
            while data[len(values)] is not None:
                values.append(data[len(values)].decode("utf-8"))
            return values
        finally:
            self.lib.afc_dictionary_free(data)

    def stat(self, path):
        fields = self._strings(self.lib.afc_get_file_info, path.encode())
        return dict(zip(fields[::2], fields[1::2]))

    def space(self):
        fields = self._strings(self.lib.afc_get_device_info)
        info = dict(zip(fields[::2], fields[1::2]))
        return int(info["FSTotalBytes"]), int(info["FSFreeBytes"])

    def listdir(self, path):
        return self._strings(self.lib.afc_read_directory, path.encode())

    def mkdir(self, path):
        _check(self.lib.afc_make_directory(self.client, path.encode()), path)

    def remove(self, path):
        _check(self.lib.afc_remove_path(self.client, path.encode()), path)

    def rename(self, old, new):
        _check(self.lib.afc_rename_path(self.client, old.encode(), new.encode()), new)

    @contextmanager
    def _file(self, path, mode):
        handle = c.c_uint64()
        _check(self.lib.afc_file_open(self.client, path.encode(), mode, c.byref(handle)), path)
        try:
            yield handle
        finally:
            _check(self.lib.afc_file_close(self.client, handle), path)

    def download(self, path, output):
        size = int(self.stat(path)["st_size"])
        buffer = c.create_string_buffer(64 * 1024)
        count = c.c_uint32()
        with self._file(path, 1) as handle:
            while size:
                _check(self.lib.afc_file_read(self.client, handle, buffer,
                                              min(size, len(buffer)), c.byref(count)), path)
                if not count.value:
                    raise OSError(f"Неполный файл на устройстве: {path}")
                output.write(buffer.raw[:count.value])
                size -= count.value

    def upload(self, path, source):
        count = c.c_uint32()
        with self._file(path, 3) as handle:
            while chunk := source.read(64 * 1024):
                _check(self.lib.afc_file_write(self.client, handle, chunk,
                                               len(chunk), c.byref(count)), path)
                if count.value != len(chunk):
                    raise OSError(f"Неполная запись на устройство: {path}")
