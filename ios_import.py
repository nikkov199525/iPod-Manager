"""Append media to a paired legacy iOS device through its AirTraffic service.

The wire format was checked on an iPod touch 4. Grappa metadata signing uses
the published fixed-host protocol from Rustunes (MIT, Feim Biba, 2026).
See Rustunes-LICENSE.txt and https://github.com/fbiba/rustunes/blob/master/docs/02-atc-sync-protocol.md.
"""

from __future__ import annotations

import ctypes as c
import hashlib
import hmac
import io
import os
import plistlib
import sqlite3
import struct
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager, suppress
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from Crypto.Cipher import AES
from mutagen import File as MutagenFile

import ios_media
import ios_usb
import ipod_audio

SYNC_DIR = "/iTunes_Control/Sync/Media"
SYNC_FILE = SYNC_DIR + "/Sync_00000000.plist"
HOST_REQUEST = bytes.fromhex(
    "0101" + "11" * 16 +
    "0440bc2785e0dbf166361e07980a5ea48dba95b3b8ea265d62aefea51bb7b190e0"
    "b77126290ad39bb13fecc08c25a9561c517ac11e64905da029e61bdfd0ba22c313"
)
BATCH_SIZE = 32
SYNC_ATTEMPTS = 4
SYNC_WAIT_SECONDS = 240


class BatchVerificationError(OSError):
    """Some new assets were not fully committed by the device."""


def _sign_metadata(reply, data):
    if len(reply) != 83 or reply[:2] != b"\x01\x01" or reply[18] != 64:
        raise RuntimeError("Неизвестный ответ Grappa от устройства.")
    decoded = AES.new(b"\x95" * 16, AES.MODE_CBC, iv=reply[2:18]).decrypt(reply[19:])
    mask = bytes.fromhex("c6c7c4c5cacbc8c9cecfcccdb2b3b0b1")
    key = bytes(a ^ b ^ m for a, b, m in zip(decoded[1:17], decoded[39:55], mask))
    key = AES.new(bytes.fromhex("7776eb98ab6ce602e8e892e41ba7e915"), AES.MODE_ECB).encrypt(key)
    digest = hmac.digest(key, data, "sha1")
    mask = bytes.fromhex("f9fafbfcfdfefff0f1f2f3f4f5f6f7e8e9eaebec")
    return b"\x01" + bytes(a ^ b ^ m for a, b, m in zip(digest, decoded[18:38], mask))


class AirTraffic:
    def __init__(self, lib, client):
        self.lib = lib
        self.client = client
        self.session = 1

    def send(self, command, params=None):
        msg = {"Command": command, "Session": self.session}
        if params is not None:
            msg["Params"] = params
        data = plistlib.dumps(msg, fmt=plistlib.FMT_BINARY)
        packet = struct.pack("<I", len(data)) + data
        offset = 0
        while offset < len(packet):
            count = c.c_uint32()
            status = self.lib.service_send(self.client, packet[offset:], len(packet) - offset,
                                           c.byref(count))
            if status or not count.value:
                raise ios_usb.AirTrafficTransportError(f"Не удалось отправить {command} ({status}).")
            offset += count.value

    def read(self, deadline):
        def receive(size):
            return ios_usb._receive(self.lib, self.client, size,
                                    max(1, int((deadline - time.monotonic()) * 1000)))

        size, = struct.unpack("<I", receive(4))
        if not 0 < size <= 4 * 1024 * 1024:
            raise OSError("Недопустимый размер ответа AirTraffic.")
        message = plistlib.loads(receive(size))
        if not isinstance(message, dict):
            raise OSError("Неизвестный ответ AirTraffic.")
        return message

    def wait(self, commands):
        deadline = time.monotonic() + SYNC_WAIT_SECONDS
        while time.monotonic() < deadline:
            reply = self.read(deadline)
            cmd = reply.get("Command")
            if cmd == "Ping":
                self.send("Pong")
            elif cmd == "SyncFailed":
                code = reply.get("Params", {}).get("ErrorCode")
                raise OSError(f"iOS отклонила синхронизацию (AirTraffic {code}).")
            elif cmd in commands:
                if reply.get("Session") != self.session:
                    raise OSError("Устройство вернуло ответ другой сессии синхронизации.")
                return reply
        raise ios_usb.AirTrafficTransportError("Не получено подтверждение синхронизации iOS.")

    def cancel(self):
        with suppress(Exception):
            self.send("SyncFailed", {"ErrorCode": (1 << 64) - 1})


@dataclass
class LibraryState:
    library_id: str
    anchor: str
    info: dict
    db_pid: int
    tracks: list
    item_ids: set
    playlist_ids: set


def _ordinary_playlists(db, primary):
    """Keep the system, root and Genius containers out of clear operations."""
    columns = {r[1] for r in db.execute("PRAGMA table_info(container)")}
    if "container_pid" not in columns:
        return set()
    db.row_factory = sqlite3.Row
    playlists = set()
    for row in db.execute("SELECT * FROM container"):
        entry = dict(row)
        if entry["container_pid"] != primary and not any(entry.get(key) for key in
                ("is_hidden", "is_master", "is_primary", "distinguished_kind",
                 "smart_is_genius", "is_ignored_syncing", "is_src_remote")):
            playlists.add(entry["container_pid"])
    return playlists


def _state(afc, folder):
    """Read the identity and current anchor of the existing legacy library."""
    prefs = io.BytesIO()
    afc.download(ios_media.ITUNES + "/iTunesPrefs", prefs)
    data = prefs.getvalue()
    if data[:4] != b"frpd" or len(data) < 44:
        raise RuntimeError("Не удалось определить идентификатор существующей медиатеки iOS.")
    library_id = data[36:44][::-1].hex().upper()
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        path = Path(temp) / "MediaLibrary.sqlitedb"
        ios_media.copy_media_library(afc, path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA trusted_schema = OFF")
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("Медиатека iOS повреждена.")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            fields = {r[1] for r in db.execute("PRAGMA table_info(item_extra)")}
            if not {"db_info", "_MLDatabaseProperties", "item", "item_extra"} <= tables or not {
                    "audio_format", "bit_rate", "media_kind"} <= fields or "item_playback" in tables:
                raise RuntimeError("Эта схема медиатеки iOS пока не поддерживается для записи.")
            row = db.execute("""SELECT db_pid,primary_container_pid,audio_language,subtitle_language
                                 FROM db_info""").fetchone()
            if row is None:
                raise RuntimeError("В медиатеке iOS нет сведений о библиотеке.")
            anchor_row = db.execute("""SELECT value FROM _MLDatabaseProperties
                                       WHERE key='MLSyncClientSyncAnchor'""").fetchone()
            anchor = str(anchor_row[0]) if anchor_row else "0"
            if not anchor.isdecimal():
                raise RuntimeError("Неизвестный формат счётчика синхронизации iOS.")
            ids = {r[0] for r in db.execute("SELECT item_pid FROM item")}
            playlists = _ordinary_playlists(db, row[1])
        tracks = ios_media._sqlite_library(path)["mhlt"]
    return LibraryState(library_id, anchor,
                        {"primary_container_pid": row[1], "audio_language": row[2],
                         "subtitle_language": row[3]}, row[0], tracks, ids, playlists)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


@dataclass
class Asset:
    file: Path
    name: str
    size: int
    digest: bytes
    operation: dict
    source_key: str = ""

    @property
    def pid(self):
        return self.operation["pid"]


def _prepare(source, cache, index, reduce_to):
    if source.suffix.lower() == ".m4p":
        raise RuntimeError("Защищённые покупки M4P не поддерживаются.")
    plan = ipod_audio.plan_for(source, reduce_to)
    prepared = ipod_audio.prepare(source, plan, cache, f"audio-{index}", measure_sound_check=False)
    audio = MutagenFile(prepared.file, easy=True)
    if audio is None or audio.info is None:
        raise ValueError(f"Не удалось прочитать аудиофайл: {source.name}")
    info = audio.info
    extension = prepared.file.suffix.lower()
    codec = getattr(info, "codec", "")
    if extension == ".mp3":
        audio_format = {1: 301, 2: 302, 2.5: 303}.get(getattr(info, "version", 1), 301)
        kind = "MPEG Audio"
    elif extension in (".m4a", ".m4b") and codec == "alac":
        audio_format, kind = 601, "Apple Lossless audio file"
    elif extension in (".m4a", ".m4b") and codec in ("mp4a.40.2", "mp4a.40.5", "mp4a.40.29"):
        audio_format = {"mp4a.40.2": 502, "mp4a.40.5": 508, "mp4a.40.29": 509}[codec]
        kind = "AAC audio file"
    else:
        raise ValueError(f"Неподдерживаемый формат после преобразования: {source.name}")
    tags = audio.tags or {}

    def tag(key, default=""):
        values = tags.get(key)
        return str(values[0]) if values else default

    def number(key):
        value = tag(key).split("/", 1)
        return tuple(int(s) if s.isdecimal() and len(s) < 6 else 0 for s in (value + ["0"])[:2])

    title = tag("title", source.stem)
    artist = tag("artist")
    album = tag("album", " ")
    album_artist = tag("albumartist")
    composer = tag("composer")
    track, track_count = number("tracknumber")
    disc, disc_count = number("discnumber")
    year = tag("date")[:4]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    operation = {"operation": "insert_track", "pid": uuid.uuid4().int >> 65,
                 "item": {"title": title, "sort_name": title, "artist": artist, "sort_artist": artist,
                          "album": album, "sort_album": album, "album_artist": album_artist,
                          "sort_album_artist": album_artist, "composer": composer,
                          "sort_composer": composer, "genre": tag("genre", " "),
                          "grouping": "", "comment": tag("comment"), "description": "",
                          "track_number": track, "track_count": track_count,
                          "disc_number": disc, "disc_count": disc_count,
                          "year": int(year) if year.isdecimal() else 0,
                          "album_pid": 0, "artist_pid": 0, "is_song": True,
                          "total_time_ms": round(info.length * 1000), "date_created": now},
                 "item_stats": {"play_count_user": 0, "play_count_recent": 0, "has_been_played": False,
                                "skip_count_user": 0, "skip_count_recent": 0},
                 "avformat_info": {"bit_rate": round(info.bitrate / 1000),
                                   "audio_format": audio_format, "sample_rate": info.sample_rate},
                 "location": {"kind": kind}}
    return Asset(prepared.file, source.name, prepared.file.stat().st_size,
                 _digest(prepared.file), operation)


def _remote_digest(afc, path):
    with tempfile.TemporaryFile() as stream:
        afc.download(path, stream)
        stream.seek(0)
        return hashlib.file_digest(stream, "sha256").digest()


def _matching_track(afc, asset, tracks):
    for track in tracks:
        # iOS sometimes normalizes the tags. The known file size is a much
        # cheaper candidate filter, and the digest is the actual proof.
        size = track.get("FileSize")
        if size and size != asset.size:
            continue
        if not size and track.get("Title") != asset.operation["item"]["title"]:
            continue
        path = track["Location"]
        try:
            if int(afc.stat(path)["st_size"]) == asset.size and _remote_digest(afc, path) == asset.digest:
                return track
        except FileNotFoundError:
            continue
    return None


def _source_key(source, reduce_to):
    # Source content, filename (used as fallback title) and conversion setting.
    digest = hashlib.sha256(_digest(source))
    digest.update(source.name.encode("utf-8"))
    digest.update(str(reduce_to).encode("ascii"))
    return digest.hexdigest()


def _upload_audio(afc, asset, record_path):
    folder = f"/iTunes_Control/Music/F{asset.pid % 50:02d}"
    try:
        if afc.stat(folder)["st_ifmt"] != "S_IFDIR":
            raise RuntimeError("Каталог музыки iOS недоступен.")
    except FileNotFoundError:
        afc.mkdir(folder)
    names = {name.casefold() for name in afc.listdir(folder)}
    while True:
        name = uuid.uuid4().hex[:8].upper() + asset.file.suffix.lower()
        if name.casefold() not in names:
            break
    remote = folder + "/" + name
    record_path(asset.pid, remote)
    try:
        with asset.file.open("rb") as stream:
            afc.upload(remote, stream)
        if int(afc.stat(remote)["st_size"]) != asset.size:
            raise OSError(f"Неполная запись: {asset.name}")
    except Exception:
        with suppress(OSError):
            afc.remove(remote)
        raise
    return remote


def _asset_requests(reply, assets, old_ids):
    requested = reply.get("Params", {}).get("AssetManifest", {}).get("Media", [])
    by_id = {str(asset.pid): asset for asset in assets}
    audio = {}
    ancillary = []
    for request in requested:
        asset_id = request.get("AssetID")
        parts = request.get("Variant", {}).get("AssetParts")
        if not request.get("IsDownload") or not isinstance(parts, int):
            raise OSError("Неизвестный запрос файла от iOS.")
        # Older devices may request an audio file together with ancillary
        # artwork or Genius parts, including the first track in an empty library.
        if asset_id in by_id and 0 < parts <= 15 and parts & 1:
            audio[asset_id] = by_id[asset_id]
        elif ((asset_id in old_ids and parts in (2, 4, 6, 8, 10, 12, 14))
              or (asset_id == "1" and parts == 4)):
            ancillary.append(asset_id)
        else:
            raise OSError("iOS запросила неизвестный файл или неподдерживаемые данные.")
    if audio.keys() != by_id.keys():
        raise OSError("iOS запросила не все добавляемые аудиофайлы.")
    return audio, ancillary


def _stage(afc, payload, signature, record_stage=None):
    # The two staging names are fixed by the protocol. Never overwrite another host's work.
    names = afc.listdir(SYNC_DIR)
    if any(Path(path).name in names for path in (SYNC_FILE, SYNC_FILE + ".cig")):
        raise RuntimeError("На iPod уже есть незавершённый пакет синхронизации.")
    written = []
    try:
        for path, data in ((SYNC_FILE, payload), (SYNC_FILE + ".cig", signature)):
            if record_stage is not None:
                record_stage(path, data)
            written.append(path)
            afc.upload(path, io.BytesIO(data))
    except Exception:
        for path in written:
            with suppress(OSError):
                afc.remove(path)
        raise


def _sync_operations(device, state, changes, assets, progress, record_path=None, record_stage=None):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    operations = [{"operation": "update_db_info", "pid": state.db_pid, "db_info": state.info}]
    operations.extend(changes)
    payload = plistlib.dumps({"timestamp": now, "revision": 0, "operations": operations},
                             fmt=plistlib.FMT_BINARY)
    with ios_usb._airtraffic(device) as (lib, client):
        status = ios_usb._sync_status(lambda size: ios_usb._receive(lib, client, size))
        if status.get("version") != 1 or not status.get("manual"):
            raise RuntimeError("Устройство не разрешает ручную синхронизацию AirTraffic v1.")
        channel = AirTraffic(lib, client)
        channel.send("RequestingSync", {
            "HostInfo": {"SyncHostName": "iPod Manager", "SyncedDataclasses": ["Media"],
                         "Version": "11.1.0.126", "LibraryID": state.library_id, "Grappa": HOST_REQUEST},
            "Dataclasses": ["Media"], "DataclassAnchors": {"Media": state.anchor}})
        try:
            ready = channel.wait({"ReadyForSync"})["Params"]
            if ready["DataclassAnchors"]["Media"] != state.anchor:
                raise RuntimeError("Медиатека изменилась во время синхронизации. Повторите F5.")
            signature = _sign_metadata(ready["DeviceInfo"]["Grappa"], payload)
            progress("Передача изменений медиатеки iOS…")
            with ios_usb.connect(device) as afc:
                _stage(afc, payload, signature, record_stage)
            channel.send("FinishedSyncingMetadata", {"SyncTypes": {"Media": 1},
                                                      "DataclassAnchors": {"Media": state.anchor}})
            manifest = channel.wait({"AssetManifest", "SyncFinished"})
            if manifest["Command"] == "SyncFinished":
                if assets:
                    raise OSError("Устройство не запросило аудиофайлы.")
                return
            audio, ancillary = _asset_requests(manifest, assets, {str(pid) for pid in state.item_ids})
            with ios_usb.connect(device) as afc:
                for asset_id, asset in audio.items():
                    progress(f"Копирование в «Музыку»: {asset.name}")
                    path = _upload_audio(afc, asset, record_path)
                    channel.send("FileComplete", {"Dataclass": "Media", "AssetPath": path,
                                                  "AssetID": asset_id})
            for asset_id in ancillary:
                channel.send("FileError", {"Dataclass": "Media", "AssetID": asset_id,
                                           "ErrorCode": 16, "ErrorIsVisible": False})
            channel.wait({"SyncFinished"})
        except Exception:
            channel.cancel()
            raise


def _verify(device, state, assets, compare_bytes, progress):
    library = ios_media.library(device)
    by_id = {track["dbid"]: track for track in library["mhlt"]}
    if not {track["dbid"] for track in state.tracks} <= by_id.keys():
        raise OSError("После синхронизации не все прежние треки обнаружены в медиатеке.")
    with ios_usb.connect(device) as afc:
        for asset in assets:
            progress(f"Проверка медиатеки iOS: {asset.name}")
            track = by_id.get(asset.pid)
            if not track:
                raise BatchVerificationError(f"Трек отсутствует в медиатеке: {asset.name}")
            path = track["Location"]
            try:
                size = int(afc.stat(path)["st_size"])
            except FileNotFoundError as exc:
                raise BatchVerificationError(f"Файл отсутствует на iPod: {asset.name}") from exc
            if size != asset.size:
                raise BatchVerificationError(f"Размер аудиофайла не совпадает: {asset.name}")
            if compare_bytes and _remote_digest(afc, path) != asset.digest:
                raise BatchVerificationError(f"Содержимое аудиофайла не совпадает: {asset.name}")
    return by_id


def _verify_deleted(device, before, deleted, playlists, cache, progress):
    with ios_usb.connect(device) as afc:
        after = _state(afc, cache)
        if deleted & after.item_ids or playlists & after.playlist_ids:
            raise OSError("Не все выбранные записи удалены из медиатеки iOS.")
        if not (before.item_ids - deleted) <= after.item_ids:
            raise OSError("После удаления изменились другие записи медиатеки iOS.")
        if not (before.playlist_ids - playlists) <= after.playlist_ids:
            raise OSError("После удаления изменились другие плейлисты iOS.")

        # Older devices may leave a file after committing the catalog operation.
        # Remove only a confirmed deleted track's unreferenced music file.
        kept_paths = {track["Location"] for track in after.tracks}
        paths = {track["Location"] for track in before.tracks
                 if track["dbid"] in deleted} - kept_paths
        for path in paths:
            try:
                info = afc.stat(path)
            except FileNotFoundError:
                continue
            if not path.startswith(ios_media.CONTROL + "/Music/") or info["st_ifmt"] != "S_IFREG":
                raise OSError(f"iOS оставила файл удалённой записи: {path}")
            progress(f"Удаление файла: {Path(path).name}")
            afc.remove(path)
        return after


def _delete_music(device, track_ids, progress, *, clear=False):
    """Ask iOS to remove selected catalog records, or all user media and playlists."""
    deleted = 0
    with tempfile.TemporaryDirectory(prefix="ipod-ios-delete-") as temp:
        cache = Path(temp)
        with ios_usb.connect(device) as afc:
            state = _state(afc, cache)
        requested = state.item_ids if clear else set(track_ids)
        if requested - state.item_ids:
            raise ValueError("Список треков изменился. Обновите содержимое iPod.")
        operations = [{"operation": "delete_track", "pid": pid} for pid in sorted(requested)]
        if clear:
            operations.extend({"operation": "delete_playlist", "pid": pid}
                              for pid in sorted(state.playlist_ids))
        for offset in range(0, len(operations), BATCH_SIZE):
            batch = operations[offset:offset + BATCH_SIZE]
            tracks = {op["pid"] for op in batch if op["operation"] == "delete_track"}
            playlists = {op["pid"] for op in batch if op["operation"] == "delete_playlist"}
            progress(f"Удаление записей из медиатеки iOS: {len(batch)}")
            try:
                _sync_operations(device, state, batch, [], progress)
            except Exception as exc:
                try:
                    state = _verify_deleted(device, state, tracks, playlists, cache, progress)
                except Exception:
                    if isinstance(exc, ios_usb.AirTrafficTransportError):
                        raise exc
                    raise RuntimeError(f"Удаление iOS прервано. Подтверждено треков: {deleted}. "
                                       f"Нажмите F2, чтобы проверить медиатеку. {exc}") from exc
            else:
                state = _verify_deleted(device, state, tracks, playlists, cache, progress)
            deleted += len(tracks)
    return deleted


def _journal_path(device):
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "state"))
    key = hashlib.sha256(device.ios_udid.encode()).hexdigest()
    return base / "iPodManager" / "ios-pending" / (key + ".plist")


@contextmanager
def _mutation_lock(device):
    """Keep another manager process from recovering an active transfer."""
    journal = _journal_path(device)
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield journal


def _save_pending(journal, pending):
    temporary = journal.with_suffix(".tmp")
    with temporary.open("wb") as stream:
        plistlib.dump(pending, stream, fmt=plistlib.FMT_BINARY)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(journal)


def _completed_path(journal):
    return journal.with_name(journal.stem + "-completed.plist")


def _load_completed(journal):
    path = _completed_path(journal)
    if path.exists():
        with path.open("rb") as stream:
            return plistlib.load(stream)
    return {"library_id": "", "db_pid": 0, "files": {}}


def _same_library(state, record):
    return (state.library_id, state.db_pid) == (record["library_id"], record["db_pid"])


def _remember_completed(journal, completed, state, records, tracks):
    if completed is None:
        return
    if not _same_library(state, completed):
        completed.update(library_id=state.library_id, db_pid=state.db_pid, files={})
    for record in records:
        key = record.get("source_key")
        track = tracks.get(record["pid"])
        if key and track:
            completed["files"][key] = {"pid": record["pid"], "size": record["size"],
                                        "path": track["Location"]}
    _save_pending(_completed_path(journal), completed)


def _validated_sources(device, completed, cache, progress):
    if not completed["files"]:
        return set()
    progress("Проверка уже перенесённых треков…")
    known = set()
    with ios_usb.connect(device) as afc:
        state = _state(afc, cache)
        if not _same_library(state, completed):
            return known
        tracks = {track["dbid"]: track for track in state.tracks}
        for key, record in completed["files"].items():
            track = tracks.get(record["pid"])
            if not track or track["Location"] != record["path"]:
                continue
            try:
                if int(afc.stat(record["path"])["st_size"]) == record["size"]:
                    known.add(key)
            except FileNotFoundError:
                continue
    return known


def _recover_pending(device, journal, cache, progress, completed=None):
    """Keep verified tracks and remove only incomplete records from our own batch."""
    if not journal.exists():
        return set()
    with journal.open("rb") as stream:
        pending = plistlib.load(stream)
    progress("Проверка предыдущей передачи iOS…")
    with ios_usb.connect(device) as afc:
        state = _state(afc, cache)
        if not _same_library(state, pending):
            journal.unlink()
            return set()
        if not set(pending.get("prior_ids", [])) <= state.item_ids:
            raise RuntimeError("Перед повторной записью обнаружено изменение прежней медиатеки iOS.")
        # A cable interruption can leave our signed metadata package in staging.
        # Only remove files recorded before our write and matching its contents.
        for path, expected in pending.get("staged", {}).items():
            if path not in (SYNC_FILE, SYNC_FILE + ".cig"):
                continue
            try:
                actual = io.BytesIO()
                afc.download(path, actual)
            except FileNotFoundError:
                continue
            data = actual.getvalue()
            if data == expected or (len(data) >= 32 and expected.startswith(data)):
                afc.remove(path)
            else:
                raise RuntimeError("На iPod остался другой пакет синхронизации. Переподключите устройство.")
        by_id = {track["dbid"]: track for track in state.tracks}
        incomplete = set()
        complete = set()
        for record in pending["assets"]:
            pid = record["pid"]
            track = by_id.get(pid)
            if track:
                try:
                    path = track["Location"]
                    if (int(afc.stat(path)["st_size"]) == record["size"]
                            and _remote_digest(afc, path) == record["digest"]):
                        complete.add(pid)
                        continue
                except FileNotFoundError:
                    pass
            if pid in state.item_ids:
                incomplete.add(pid)
    if incomplete:
        _delete_music(device, incomplete, progress)
    with ios_usb.connect(device) as afc:
        state = _state(afc, cache)
        if not _same_library(state, pending):
            raise RuntimeError("Медиатека изменилась во время восстановления.")
        referenced = {track["Location"] for track in state.tracks}
        for record in pending["assets"]:
            path = record.get("path")
            if (not path or path in referenced or record["pid"] in complete
                    or not path.startswith(ios_media.CONTROL + "/Music/")
                    or ios_media._remote_path(path) != path):
                continue
            try:
                if afc.stat(path)["st_ifmt"] == "S_IFREG":
                    afc.remove(path)
            except FileNotFoundError:
                pass
        _remember_completed(journal, completed, state,
                            [record for record in pending["assets"] if record["pid"] in complete],
                            {track["dbid"]: track for track in state.tracks})
    journal.unlink()
    return complete


def delete_music(device, track_ids, progress, *, clear=False):
    with _mutation_lock(device) as journal, tempfile.TemporaryDirectory() as temp:
        _recover_pending(device, journal, Path(temp), progress)
        return _delete_music(device, track_ids, progress, clear=clear)


def _commit_once(device, assets, cache, progress, verify_copies, journal, completed):
    with ios_usb.connect(device) as afc:
        state = _state(afc, cache)
        batch = []
        matches = []
        for asset in assets:
            track = _matching_track(afc, asset, state.tracks)
            if track:
                progress(f"Уже на iPod: {asset.name}")
                matches.append({"pid": track["dbid"], "size": asset.size, "source_key": asset.source_key})
            else:
                batch.append(asset)
        if matches:
            _remember_completed(journal, completed, state, matches,
                                {track["dbid"]: track for track in state.tracks})
        if not batch:
            return set()
        if sum(asset.size for asset in batch) > afc.space()[1]:
            raise OSError("На устройстве недостаточно свободного места.")
        ids = state.item_ids.copy()
        for asset in batch:
            while asset.pid in ids:
                asset.operation["pid"] = uuid.uuid4().int >> 65
            ids.add(asset.pid)
    pending = {"library_id": state.library_id, "db_pid": state.db_pid,
               "prior_ids": sorted(state.item_ids),
               "assets": [{"pid": asset.pid, "size": asset.size, "digest": asset.digest,
                           "source_key": asset.source_key}
                          for asset in batch]}
    _save_pending(journal, pending)

    def record_path(pid, path):
        record = next(record for record in pending["assets"] if record["pid"] == pid)
        record["path"] = path
        _save_pending(journal, pending)

    def record_stage(path, data):
        pending.setdefault("staged", {})[path] = data
        _save_pending(journal, pending)

    try:
        _sync_operations(device, state, [asset.operation for asset in batch], batch, progress,
                         record_path, record_stage)
    except Exception as exc:
        try:
            tracks = _verify(device, state, batch, verify_copies, progress)
        except Exception:
            raise exc
        progress("Ответ о завершении не получен, записи и файлы на iPod проверены.")
    else:
        tracks = _verify(device, state, batch, verify_copies, progress)
    _remember_completed(journal, completed, state, pending["assets"], tracks)
    journal.unlink()
    return {asset.pid for asset in batch}


def _commit_assets(device, assets, cache, progress, verify_copies, completed=None):
    journal = _journal_path(device)
    copied = set()
    remaining = list(assets)
    limit = len(remaining)
    attempt = 0
    last_error = None
    while remaining:
        try:
            if journal.exists():
                copied.update(_recover_pending(device, journal, cache, progress, completed))
            remaining = [asset for asset in remaining if asset.pid not in copied]
            if not remaining:
                break
            part = remaining[:limit]
            copied.update(_commit_once(device, part, cache, progress, verify_copies, journal, completed))
            del remaining[:len(part)]
            attempt = 0
            last_error = None
        except Exception as exc:
            retryable = isinstance(exc, (ios_usb.AirTrafficTransportError, BatchVerificationError))
            # Reconnection may also temporarily fail while reconciling the previous attempt.
            retryable = retryable or (last_error is not None and journal.exists())
            last_error = exc
            attempt += 1
            if not retryable or attempt == SYNC_ATTEMPTS:
                if journal.exists():
                    try:
                        copied.update(_recover_pending(device, journal, cache, progress, completed))
                    except Exception as recovery_error:
                        raise RuntimeError(f"{exc} Восстановление продолжится при следующем F5. "
                                           f"{recovery_error}") from exc
                if all(asset.pid in copied for asset in remaining):
                    return len(copied)
                raise RuntimeError(f"{exc} В этой партии подтверждено треков: {len(copied)}.") from exc
            # Old hardware may need shorter sync sessions under load.
            limit = max(1, limit // 2)
            progress(f"Связь с iPod прервана. Повтор {attempt + 1} из {SYNC_ATTEMPTS}, "
                     f"до {limit} треков за раз: {exc}")
            time.sleep(2 ** (attempt - 1))
    return len(copied)


def add_music(device, sources, reduce_to, progress, verify_copies=True):
    """Convert in parallel and send ready batches while other tracks are prepared."""
    sources = list(sources)
    if not sources:
        return 0
    copied = 0
    workers = min(4, os.cpu_count() or 1, len(sources))
    with _mutation_lock(device) as journal, tempfile.TemporaryDirectory(prefix="ipod-ios-") as temp:
        cache = Path(temp).resolve()
        completed = _load_completed(journal)
        for attempt in range(SYNC_ATTEMPTS):
            try:
                _recover_pending(device, journal, cache, progress, completed)
                known = _validated_sources(device, completed, cache, progress)
                break
            except OSError as exc:
                if attempt + 1 == SYNC_ATTEMPTS:
                    raise
                progress(f"Проверка предыдущей загрузки, повтор {attempt + 2} из {SYNC_ATTEMPTS}: {exc}")
                time.sleep(2 ** attempt)
        seen = set()
        todo = iter(enumerate(sources))
        pending = {}
        processed = 0

        def prepare(index, source):
            key = _source_key(source, reduce_to)
            if key in known:
                progress(f"Уже на iPod: {source.name}")
                return None
            progress(f"Подготовка: {source.name}")
            asset = _prepare(source, cache, index, reduce_to)
            asset.source_key = key
            return asset

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="iOSAudio") as pool:
            def fill():
                # Bound the amount of converted audio awaiting USB transfer.
                while len(pending) < BATCH_SIZE:
                    job = next(todo, None)
                    if job is None:
                        break
                    index, source = job
                    pending[pool.submit(prepare, index, source)] = index

            fill()
            try:
                while pending:
                    done, waiting = wait(pending, return_when=FIRST_COMPLETED)
                    if waiting:
                        # Coalesce quickly ready files without waiting on long conversions.
                        extra, _ = wait(waiting, timeout=2)
                        done.update(extra)
                    ready = []
                    for future in sorted(done, key=pending.get):
                        pending.pop(future)
                        asset = future.result()
                        if asset is not None:
                            ready.append(asset)
                    fill()
                    batch = []
                    for asset in ready:
                        if asset.digest not in seen:
                            seen.add(asset.digest)
                            batch.append(asset)
                    if batch:
                        copied += _commit_assets(device, batch, cache, progress, verify_copies, completed)
                    processed += len(done)
                    progress(f"Обработано: {processed} из {len(sources)}. Добавлено: {copied}.")
                    for asset in ready:
                        if asset.file.parent == cache:
                            asset.file.unlink(missing_ok=True)
            except Exception as exc:
                for future in pending:
                    future.cancel()
                raise RuntimeError(f"Синхронизация iOS прервана. Перед ошибкой подтверждено "
                                   f"треков: {copied}. Повторите F5 для той же папки и битрейта, "
                                   f"проверенные файлы будут пропущены. {exc}") from exc
    return copied
