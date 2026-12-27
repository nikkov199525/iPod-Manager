"""Read iOS media libraries and transfer files through the public AFC service."""

import hashlib
import shutil
import sqlite3
import struct
import tempfile
import uuid
from contextlib import closing, suppress
from pathlib import Path, PurePosixPath

from iTunesDB_Parser.parser import parse_itunesdb
from ios_usb import connect

CONTROL = "/iTunes_Control"
ITUNES = CONTROL + "/iTunes"
FILES = "/Files"
VIDEO = {".mp4", ".m4v", ".mov", ".3gp"}
AUDIO = {".mp3", ".m4a", ".m4b", ".m4p", ".aac", ".wav", ".aiff", ".aif", ".caf"}


def _remote_path(location):
    """Translate a database location into an AFC path confined to the media tree."""
    path = location.replace(":", "/").lstrip("/")
    for prefix in ("private/var/mobile/Media/", "var/mobile/Media/", "Media/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    if path.startswith("iPod_Control/"):
        path = "iTunes_Control/" + path[len("iPod_Control/"):]
    if path.startswith("Music/"):
        path = "iTunes_Control/" + path
    if not path.startswith(("iTunes_Control/Music/", "Podcasts/", "Purchases/",
                            "iTunes_Control/Podcasts/", "iTunes_Control/Video/")):
        return None
    if any(part in ("", ".", "..") or "\\" in part or "\0" in part for part in path.split("/")):
        return None
    return "/" + path


def _walk(afc, root):
    try:
        children = afc.listdir(root)
    except FileNotFoundError:
        return
    for name in children:
        if name in (".", "..") or "/" in name or "\\" in name or not name:
            continue
        path = root + "/" + name
        kind = afc.stat(path)["st_ifmt"]
        if kind == "S_IFREG":
            yield path
        elif kind == "S_IFDIR":
            yield from _walk(afc, path)


def _track(path, identifier, **fields):
    file = PurePosixPath(path)
    media = 2 if file.suffix.lower() in VIDEO else 8 if file.suffix.lower() == ".m4b" else 1
    return {"dbid": identifier, "Location": path, "Title": file.stem,
            "mediaType": media, "filetype": file.suffix[1:].upper(), **fields}


def _playlists(db, tables, tracks):
    if "container" not in tables:
        return []
    columns = {r[1] for r in db.execute("PRAGMA table_info(container)")}
    if not {"container_pid", "name"} <= columns:
        return []
    primary = None
    if "db_info" in tables:
        info = {r[1] for r in db.execute("PRAGMA table_info(db_info)")}
        if "primary_container_pid" in info:
            row = db.execute("SELECT primary_container_pid FROM db_info LIMIT 1").fetchone()
            primary = row[0] if row else None
    groups = {}
    for row in db.execute("SELECT * FROM container"):
        group = dict(row)
        pid = group["container_pid"]
        if pid == primary or any(group.get(k) for k in ("is_hidden", "is_master", "is_primary", "smart_is_folder")):
            continue
        groups[pid] = {"playlistID": pid, "Title": group["name"], "items": []}

    if "container_item" in tables:
        members = {r[1] for r in db.execute("PRAGMA table_info(container_item)")}
        if {"container_pid", "item_pid"} <= members:
            for pid, item in db.execute("SELECT container_pid, item_pid FROM container_item"):
                if pid in groups:
                    groups[pid]["items"].append({"trackID": item})
    elif "container_items" in tables:
        # iOS 6 uses a virtual table backed by a blob. Only accept IDs present
        # in the actual catalog, since other schema versions use other layouts.
        ids = {track["trackID"] for track in tracks}
        for pid, data in db.execute("SELECT container_pid, item_pid_data FROM container_items"):
            if pid not in groups or not isinstance(data, bytes) or len(data) % 8:
                continue
            groups[pid]["items"] = [{"trackID": item} for item, in struct.iter_unpack("<q", data)
                                    if item in ids]
    return list(groups.values())


def _sqlite_library(path):
    tracks = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema = OFF")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"item", "item_extra", "base_location"} <= tables:
            raise sqlite3.DatabaseError("Unsupported MediaLibrary schema")
        query = """SELECT *, b.path AS base_path FROM item i
                   JOIN item_extra e ON e.item_pid = i.item_pid
                   LEFT JOIN base_location b ON b.base_location_id = i.base_location_id"""
        item_columns = {r[1] for r in db.execute("PRAGMA table_info(item)")}
        for table, key in (("item_artist", "item_artist_pid"), ("album", "album_pid"),
                           ("album_artist", "album_artist_pid"), ("genre", "genre_id")):
            if table in tables and key in item_columns:
                query += f" LEFT JOIN {table} USING ({key})"
        for row in db.execute(query):
            item = dict(row)
            location = item.get("location")
            if not isinstance(location, str) or not location:
                continue
            if item.get("extension") and not PurePosixPath(location).suffix:
                location += "." + item["extension"].lstrip(".")
            base = item.get("base_path") or ""
            remote = _remote_path(location) or _remote_path(base.rstrip("/") + "/" + location)
            if not remote:
                continue
            track = _track(remote, item["item_pid"], Artist=item.get("item_artist") or item.get("album_artist"),
                           Album=item.get("album"), Genre=item.get("genre"), year=item.get("year"),
                           trackNumber=item.get("track_number"), bitrate=item.get("bit_rate"),
                           FileSize=item.get("file_size"))
            if item.get("title"):
                track["Title"] = item["title"]
            if item.get("has_video"):
                track["mediaType"] = 2
            if item.get("is_podcast") or "Podcasts/" in remote:
                track["mediaType"] = 4
            elif item.get("is_audible_audio_book"):
                track["mediaType"] = 8
            track["trackID"] = item["item_pid"]
            tracks.append(track)
        return {"mhlt": tracks, "mhlp": _playlists(db, tables, tracks)}


def copy_media_library(afc, local):
    """Keep the main database and any outstanding SQLite changes together."""
    for suffix in ("", "-wal", "-journal"):
        target = local.with_name(local.name + suffix)
        remote = ITUNES + "/" + target.name
        if suffix:
            try:
                afc.stat(remote)
            except FileNotFoundError:
                continue
        with target.open("wb") as stream:
            afc.download(remote, stream)


def _read_library(afc):
    with tempfile.TemporaryDirectory() as temp:
        for name in ("MediaLibrary.sqlitedb", "iTunesCDB", "iTunesDB"):
            local = Path(temp) / name
            try:
                if name == "MediaLibrary.sqlitedb":
                    copy_media_library(afc, local)
                else:
                    with local.open("wb") as target:
                        afc.download(ITUNES + "/" + name, target)
            except FileNotFoundError:
                continue
            try:
                if name == "MediaLibrary.sqlitedb":
                    return _sqlite_library(local)
                else:
                    db = parse_itunesdb(str(local))
                    for track in db["mhlt"]:
                        track["Location"] = _remote_path(track.get("Location") or "")
                    db["mhlt"] = [t for t in db["mhlt"] if t["Location"]]
                if db["mhlt"]:
                    return db
            except (sqlite3.DatabaseError, ValueError, KeyError, IndexError, TypeError, struct.error):
                continue
    tracks = [_track(path, path) for path in _walk(afc, CONTROL + "/Music")
              if PurePosixPath(path).suffix.lower() in AUDIO | VIDEO]
    return {"mhlt": tracks, "mhlp": []}


def library(device):
    with connect(device) as afc:
        device.ios_space = afc.space()
        db = _read_library(afc)
        db["files"] = list(_walk(afc, FILES))
        return db


def _file_path(path):
    if not isinstance(path, str) or not path.startswith(FILES + "/"):
        raise ValueError("Недопустимый путь в разделе «Файлы».")
    if any(part in ("", ".", "..") or "\\" in part or "\0" in part for part in path[1:].split("/")):
        raise ValueError("Недопустимый путь в разделе «Файлы».")
    return path


def upload(device, paths, progress, safe_name, verify):
    with connect(device) as afc:
        try:
            folder = afc.stat(FILES)
        except FileNotFoundError:
            afc.mkdir(FILES)
        else:
            if folder["st_ifmt"] != "S_IFDIR":
                raise OSError("Каталог /Files недоступен.")
        names = {name.casefold() for name in afc.listdir(FILES)}
        for path in paths:
            name = safe_name(path.name, "file")
            candidate = name
            index = 2
            while candidate.casefold() in names:
                candidate = f"{Path(name).stem} ({index}){Path(name).suffix}"
                index += 1
            progress(f"Копирование: {candidate}")
            temporary = FILES + "/." + uuid.uuid4().hex + ".partial"
            try:
                with path.open("rb") as source:
                    afc.upload(temporary, source)
                    if int(afc.stat(temporary)["st_size"]) != source.tell():
                        raise OSError(f"Неполная запись: {candidate}")
                    if verify:
                        source.seek(0)
                        expected = hashlib.file_digest(source, "sha256").digest()
                        with tempfile.TemporaryFile() as copy:
                            afc.download(temporary, copy)
                            copy.seek(0)
                            if hashlib.file_digest(copy, "sha256").digest() != expected:
                                raise OSError(f"Ошибка проверки: {candidate}")
                afc.rename(temporary, _file_path(FILES + "/" + candidate))
            except Exception:
                with suppress(OSError):
                    afc.remove(temporary)
                raise
            names.add(candidate.casefold())


def delete_files(device, paths, progress):
    paths = [_file_path(path) for path in paths]
    with connect(device) as afc:
        for path in paths:
            if afc.stat(path)["st_ifmt"] != "S_IFREG":
                raise OSError(f"Недоступный файл: {path}")
            progress(f"Удаление: {path}")
            afc.remove(path)


def _download(afc, remote, destination):
    target = destination.open("xb")
    try:
        with target:
            afc.download(remote, target)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return destination


def _copy_track(afc, remote, folder, name, progress):
    """Keep local edits, even when two different tracks share the same title."""
    destination = folder / name
    if not destination.exists():
        return _download(afc, remote, destination)
    with tempfile.TemporaryFile(dir=folder) as source:
        afc.download(remote, source)
        size = source.tell()
        source.seek(0)
        digest = hashlib.file_digest(source, "sha256").digest()
        stem, suffix = destination.stem, destination.suffix
        number = 2
        while destination.exists():
            if destination.is_file() and destination.stat().st_size == size:
                with destination.open("rb") as existing:
                    if hashlib.file_digest(existing, "sha256").digest() == digest:
                        progress(f"Уже скопировано: {destination.name}")
                        return None
            destination = folder / f"{stem} ({number}){suffix}"
            number += 1
        source.seek(0)
        target = destination.open("xb")
        try:
            with target:
                shutil.copyfileobj(source, target)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return destination


def export(device, tracks, folder, progress, safe_name, unique_path):
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    results = []
    with connect(device) as afc:
        for track in tracks:
            if "raw_path" in track:
                remote = _file_path(track["raw_path"])
                name = safe_name(PurePosixPath(remote).name, "file")
            else:
                remote = _remote_path(track["Location"])
                if not remote:
                    raise ValueError("Недопустимый путь в медиатеке iOS.")
                file = PurePosixPath(remote)
                artist = safe_name(track.get("Artist"), "Неизвестный исполнитель")
                title = safe_name(track.get("Title"), file.stem)
                name = f"{artist} - {title}{file.suffix.lower()}"
                progress(f"Сверка: {name}")
                destination = _copy_track(afc, remote, folder, name, progress)
                if destination is not None:
                    results.append(destination)
                continue
            destination = unique_path(folder, name)
            progress(f"Копирование: {name}")
            results.append(_download(afc, remote, destination))
    return results
