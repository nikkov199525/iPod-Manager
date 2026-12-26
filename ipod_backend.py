"""Portable, directed operations on Nano 6/7 media libraries.

The binary database readers/writers in this directory are vendored from
iOpenPod (MIT); this module keeps file-manager operations separate from its
whole-library synchronization workflow.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

import ipod_audio
import ios_media
import ios_usb
import ios_import
from GUI.device_scanner import scan_for_ipods
from device_info import DeviceInfo, resolve_itdb_path, set_current_device
from iTunesDB_Parser.parser import parse_itunesdb
from iTunesDB_Parser.playcounts import merge_playcounts, parse_playcounts
from iTunesDB_Writer.mhit_writer import generate_dbid
from ipod_models import capabilities_for_family_gen
from SyncEngine.pc_library import AUDIO_EXTENSIONS, MEDIA_EXTENSIONS, PCTrack, PCLibrary
from SyncEngine.sync_executor import SyncExecutor
from SyncEngine.transcoder import find_ffmpeg, needs_transcoding


CATEGORIES = ("Музыка", "Видео", "Подкасты", "Аудиокниги", "Файлы")
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".avi", ".mkv", ".wmv", ".webm"}
BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# System folders that Windows creates on the iPod volume; they are neither
# backed up nor restored, and restore must not delete them.
SYSTEM_DIRS = {"System Volume Information", "$RECYCLE.BIN", ".Spotlight-V100", ".Trashes"}
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
Progress = Callable[[str], None]
# Answers to add_files' on_track_error.
ON_ERROR_ROLLBACK, ON_ERROR_COMMIT, ON_ERROR_SKIP = "rollback", "commit", "skip"


class CacheCleanupError(RuntimeError):
    def __init__(self, cache: Path, cause: PermissionError):
        super().__init__(f"Windows не даёт удалить кэш {cache}: {cause}")
        self.uploaded = 0


class UploadVerificationError(RuntimeError):
    """The database was committed, but its new content was not fully verified."""


def scan_devices() -> list[DeviceInfo]:
    devices = [d for d in scan_for_ipods()
               if d.model_family == "iPod Nano"
               and d.generation in ("6th Gen", "7th Gen", "(6th/7th gen)")]
    try:
        return devices + ios_usb.scan()
    except OSError:
        if devices:
            return devices
        raise


def _root(device: DeviceInfo) -> Path:
    if getattr(device, "ios_udid", ""):
        raise RuntimeError("Эта операция доступна только для iPod nano.")
    root = Path(device.path).resolve()
    if not (root / "iPod_Control").is_dir():
        raise RuntimeError("iPod отключён или его файловая система недоступна.")
    if device.model_family != "iPod Nano" or device.generation not in ("6th Gen", "7th Gen"):
        raise RuntimeError("Поддерживаются только iPod nano 6 и 7 поколений.")
    set_current_device(device)
    return root


def _database(device: DeviceInfo) -> dict:
    root = _root(device)
    path = resolve_itdb_path(str(root))
    if not path or not Path(path).is_file():
        raise RuntimeError("На iPod не найдена iTunesDB/iTunesCDB. Сначала инициализируйте его.")
    result = parse_itunesdb(str(path))
    if not isinstance(result, dict) or not isinstance(result.get("mhlt"), list):
        raise RuntimeError("База iPod повреждена или имеет неподдерживаемый формат.")
    counts = parse_playcounts(root / "iPod_Control" / "iTunes" / "Play Counts")
    if counts is not None:
        merge_playcounts(result["mhlt"], counts)
    return result


def load_library(device: DeviceInfo) -> dict:
    db = ios_media.library(device) if getattr(device, "ios_udid", "") else _database(device)
    tracks = db.get("mhlt", [])
    by_track_id = {t.get("trackID"): t.get("dbid") for t in tracks}
    playlists = {}
    seen_playlists = set()
    for pl in db.get("mhlp", []) + db.get("mhlp_podcast", []):
        if pl.get("isMaster"):
            continue
        if pl.get("playlistID") in seen_playlists:
            continue
        seen_playlists.add(pl.get("playlistID"))
        members = {by_track_id.get(item.get("trackID")) for item in pl.get("items", [])}
        base = name = pl.get("Title") or "Без имени"
        number = 2
        while name in playlists:  # keep playlists with equal names apart
            name = f"{base} ({number})"
            number += 1
        playlists[name] = members - {None}
    return {"tracks": tracks, "playlists": playlists, "files": db.get("files", []),
            "regular": db.get("mhlp", []), "smart": db.get("mhlp_smart", [])}


def track_category(track: dict) -> str:
    media = int(track.get("mediaType", 1) or 1)
    if media & 0x04:
        return "Подкасты"
    if media & 0x08:
        return "Аудиокниги"
    if media & (0x02 | 0x20 | 0x40):
        return "Видео"
    return "Музыка"


def _safe_ipod_file(root: Path, location: str) -> Path:
    parts = location.strip(":").split(":")
    if not parts or any(p in ("", ".", "..") or "/" in p or "\\" in p for p in parts):
        raise ValueError("Неверный путь файла в базе iPod.")
    path = (root.joinpath(*parts)).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Путь файла выходит за пределы iPod.")
    return path


def _safe_name(value: str, fallback: str) -> str:
    result = BAD_NAME.sub("_", str(value or "")).strip(" .")
    return result[:110] or fallback


def _unique_path(folder: Path, name: str) -> Path:
    path = folder / name
    stem, suffix = path.stem, path.suffix
    number = 2
    while path.exists():
        path = folder / f"{stem} ({number}){suffix}"
        number += 1
    return path


def _write_export_tags(path: Path, track: dict) -> None:
    import mutagen
    from mutagen import id3
    audio = mutagen.File(str(path), easy=True)
    if audio is None:
        return
    if audio.tags is None:
        audio.add_tags()
    fields = (("title", "Title", id3.TIT2), ("artist", "Artist", id3.TPE1),
              ("album", "Album", id3.TALB), ("albumartist", "Album Artist", id3.TPE2),
              ("genre", "Genre", id3.TCON), ("tracknumber", "trackNumber", id3.TRCK),
              ("date", "year", id3.TDRC))
    # WAV and AIFF have no easy interface and expose raw ID3 frames.
    raw_id3 = isinstance(audio.tags, id3.ID3)
    for key, source, frame in fields:
        value = track.get(source)
        if not value:
            continue
        if raw_id3:
            audio.tags.setall(frame.__name__, [frame(encoding=3, text=[str(value)])])
            continue
        try:
            audio[key] = [str(value)]
        except (KeyError, ValueError):
            pass
    audio.save()


def export_tracks(device: DeviceInfo, tracks: Iterable[dict], folder: Path,
                  progress: Progress = lambda _text: None) -> list[Path]:
    if getattr(device, "ios_udid", ""):
        return ios_media.export(device, tracks, folder, progress, _safe_name, _unique_path)
    root = _root(device)
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    if folder.is_relative_to(root):
        raise ValueError("Выберите папку на компьютере, а не на iPod.")
    results = []
    for track in tracks:
        source = _safe_ipod_file(root, track.get("Location", ""))
        if not source.is_file():
            raise FileNotFoundError(f"Файл на iPod не найден: {source.name}")
        name = f"{_safe_name(track.get('Artist'), 'Неизвестный исполнитель')} - " \
               f"{_safe_name(track.get('Title'), source.stem)}{source.suffix.lower()}"
        destination = _unique_path(folder, name)
        progress(f"Копирование: {name}")
        shutil.copy2(source, destination)
        try:
            _write_export_tags(destination, track)
        except Exception as exc:
            destination.unlink(missing_ok=True)
            raise RuntimeError(f"Не удалось записать теги в {name}: {exc}") from exc
        results.append(destination)
    return results


def _scan_source(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if path.is_dir():
        return [p for p in path.rglob("*") if p.is_file() and not p.is_symlink()]
    raise FileNotFoundError(path)


def _minimal_track(path: Path) -> PCTrack:
    stat = path.stat()
    details = {}
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        probe = Path(ffmpeg).with_name("ffprobe.exe" if sys.platform == "win32" else "ffprobe")
        if probe.is_file():
            command = [str(probe), "-v", "error", "-show_entries",
                       "format=duration,bit_rate:format_tags=title,artist,album",
                       "-of", "json", str(path)]
            try:
                result = subprocess.run(command, capture_output=True, text=True,
                                        encoding="utf-8", errors="replace", timeout=30,
                                        creationflags=_NO_WINDOW)
            except (OSError, subprocess.TimeoutExpired):
                result = None
            if result is not None and result.returncode == 0:
                try:
                    details = json.loads(result.stdout).get("format", {})
                except (json.JSONDecodeError, AttributeError):
                    pass
    tags = {str(k).lower(): v for k, v in details.get("tags", {}).items()}
    try:
        duration_ms = int(float(details.get("duration", 0)) * 1000)
        bitrate = int(details.get("bit_rate", 0)) // 1000
    except (ValueError, TypeError):
        duration_ms, bitrate = 0, 0
    return PCTrack(path=str(path), relative_path=path.name, filename=path.name,
                   extension=path.suffix.lower(), mtime=stat.st_mtime, size=stat.st_size,
                   title=tags.get("title") or path.stem,
                   artist=tags.get("artist") or "Неизвестный исполнитель",
                   album=tags.get("album") or "Неизвестный альбом",
                   album_artist=None, genre=None, year=None, track_number=None,
                   track_total=None, disc_number=None, disc_total=None,
                   duration_ms=duration_ms, bitrate=bitrate,
                   sample_rate=None, rating=None,
                   is_video=path.suffix.lower() in VIDEO_EXTENSIONS)


def _read_source(path: Path) -> PCTrack:
    try:
        track = PCLibrary(path.parent)._read_track(path)
    except Exception:
        track = None
    return track if track is not None else _minimal_track(path)


def _program_dir() -> Path:
    return (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent)


def _remove_aac_cache(cache: Path) -> None:
    """Retry transient Windows sharing violations after every writer has closed."""
    def retry_readonly(function, path, error):
        if not isinstance(error, PermissionError):
            raise error
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        function(path)

    for attempt in range(8):
        try:
            shutil.rmtree(cache, onexc=retry_readonly)
            return
        except PermissionError as exc:
            if attempt == 7:
                raise CacheCleanupError(cache, exc) from exc
            time.sleep(min(0.2 * 2 ** attempt, 2))


@contextmanager
def _aac_cache(uploaded: list[int], verified: list[bool] | None = None):
    root = _program_dir()
    try:
        cache = Path(tempfile.mkdtemp(prefix=".ipodmanager-cache-", dir=root)).resolve()
    except OSError as exc:
        raise RuntimeError(
            "Не удалось создать кэш рядом с программой. Разместите всю папку приложения "
            "в доступном для записи месте.") from exc
    try:
        if cache.parent != root:
            raise RuntimeError("Путь кэша выходит за пределы папки программы.")
        yield cache
    finally:
        # Keep a committed upload's cache if re-reading or verification fails.
        if not uploaded[0] or verified is None or verified[0]:
            try:
                _remove_aac_cache(cache)
            except CacheCleanupError as exc:
                exc.uploaded = uploaded[0]
                raise


def _prepare_aac(source: Path, encoded: Path, bitrate: int) -> int:
    """Create iPod-compatible AAC and return its Sound Check value."""
    prepared = ipod_audio.prepare(source, ipod_audio.Plan("aac", bitrate),
                                  encoded.parent, encoded.stem)
    return prepared.sound_check


def _can_copy_at_bitrate(source: Path, bitrate: int) -> bool:
    """Keep an already compatible track when it is no larger than the target."""
    return ipod_audio.can_copy_at_bitrate(source, bitrate)


def _save_database_files(root: Path, destination: Path) -> list[tuple[Path, Path]]:
    """Keep the old binary and SQLite databases until the whole write succeeds."""
    saved = []
    for directory in (root / "iPod_Control" / "iTunes",
                      root / "iPod_Control" / "iTunes" / "iTunes Library.itlp"):
        if not directory.is_dir():
            continue
        for source in directory.iterdir():
            if not source.is_file():
                continue
            if source.name not in ("iTunesDB", "iTunesCDB") and source.suffix not in (".itdb", ".cbk"):
                continue
            target = destination / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            saved.append((target, source))
    return saved


def _save_artwork_files(root: Path, destination: Path) -> list[tuple[Path, Path]]:
    """Keep existing covers while a directed library write rebuilds ArtworkDB."""
    saved = []
    artwork = root / "iPod_Control" / "Artwork"
    if artwork.is_dir():
        for source in artwork.rglob("*"):
            if source.is_file():
                target = destination / source.relative_to(root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                saved.append((target, source))
    return saved


def _write_database_transaction(root: Path, executor: SyncExecutor, tracks: list,
                                playlists: list, smart: list, master: str,
                                pc_file_paths: dict[int, str] | None = None,
                                require_art_ids: set[int] | None = None) -> None:
    """Restore the media databases and artwork if any part of a write fails."""
    with tempfile.TemporaryDirectory(prefix="ipodmanager_db_") as tmp:
        saved = _save_database_files(root, Path(tmp))
        artwork_saved = _save_artwork_files(root, Path(tmp)) if pc_file_paths else []
        try:
            if not executor._write_database(tracks, pc_file_paths=pc_file_paths,
                                            playlists=playlists,
                                            smart_playlists=smart,
                                            master_playlist_name=master):
                raise RuntimeError("Не удалось записать базу iPod.")
            missing_art = [track for track in tracks
                           if track.dbid in (require_art_ids or ()) and not track.mhii_link]
            if missing_art:
                raise RuntimeError("Не удалось записать обложки в базу iPod.")
        except Exception:
            if pc_file_paths:
                previous = {target for _source, target in artwork_saved}
                artwork = root / "iPod_Control" / "Artwork"
                if artwork.is_dir():
                    for path in artwork.rglob("*"):
                        if path.is_file() and path not in previous and (
                                path.name == "ArtworkDB" or
                                re.fullmatch(r"F\d+_\d+\.ithmb", path.name, re.IGNORECASE)):
                            path.unlink()
            for source, target in saved + artwork_saved:
                shutil.copy2(source, target)
            raise
    executor._delete_playcounts_file()


def _verify_uploaded_files(device: DeviceInfo, library: dict,
                           records: list[tuple[int, str, Path | None, Path]],
                           progress: Progress, compare_bytes: bool = True) -> None:
    """Check committed DB entries and media bytes before disposing of AAC input.

    Without compare_bytes only the fast checks run (database entries, file
    presence and size); the slow read-back of every file is skipped.
    """
    root = Path(device.path).resolve()
    music_root = (root / "iPod_Control" / "Music").resolve()
    by_id = {track.get("dbid"): track for track in library["tracks"]}
    sqlite_items = None
    sqlite_locations = None
    capability = capabilities_for_family_gen(device.model_family, device.generation)
    if capability.uses_sqlite_db:
        sqlite_root = root / "iPod_Control" / "iTunes" / "iTunes Library.itlp"
        library_db = sqlite_root / "Library.itdb"
        locations_db = sqlite_root / "Locations.itdb"
        if not library_db.is_file() or not locations_db.is_file():
            raise UploadVerificationError("На iPod не найдены базы SQLite после записи.")
        with closing(sqlite3.connect(str(library_db))) as connection:
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise UploadVerificationError("Повреждена база Library.itdb на iPod.")
            sqlite_items = {row[0] for row in connection.execute("SELECT pid FROM item")}
        with closing(sqlite3.connect(str(locations_db))) as connection:
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise UploadVerificationError("Повреждена база Locations.itdb на iPod.")
            sqlite_locations = {
                row[0]: (row[1], row[2])
                for row in connection.execute("SELECT item_pid, location, file_size FROM location")
            }

    for index, (dbid, location, expected_source, destination) in enumerate(records, 1):
        progress(f"Проверка iPod {index}/{len(records)}: {destination.name}")
        track = by_id.get(dbid)
        if track is None or track.get("Location") != location:
            raise UploadVerificationError(f"Трек {destination.name} отсутствует в базе iPod.")
        if not destination.is_relative_to(music_root) or not destination.is_file():
            raise UploadVerificationError(f"Файл {destination.name} отсутствует на iPod.")
        size = destination.stat().st_size
        if size <= 0:
            raise UploadVerificationError(f"Файл {destination.name} на iPod пустой.")
        if sqlite_items is not None:
            signed_id = dbid if dbid < (1 << 63) else dbid - (1 << 64)
            relative = destination.relative_to(music_root).as_posix()
            if signed_id not in sqlite_items or sqlite_locations.get(signed_id) != (relative, size):
                raise UploadVerificationError(
                    f"Трек {destination.name} отсутствует в базе SQLite iPod или размер не совпадает.")
        if compare_bytes and expected_source is not None:
            if expected_source.stat().st_size != size or _hash_file(expected_source) != _hash_file(destination):
                raise UploadVerificationError(f"Файл {destination.name} скопирован с ошибкой.")


def add_files(device: DeviceInfo, inputs: Iterable[Path], category: str,
              reduce_to: int | None, progress: Progress = lambda _text: None,
              on_library_committed: Callable[[dict], None] | None = None,
              verify_copies: bool = True,
              on_track_error: Callable[[Path, Exception], str] | None = None) -> int:
    """Copy media to the iPod and write its database.

    on_track_error is asked what to do when one track fails to convert or copy:
    ON_ERROR_ROLLBACK removes everything copied by this call, ON_ERROR_COMMIT
    stops and writes the tracks copied so far, ON_ERROR_SKIP leaves the track
    out and goes on. Without it every failure rolls back.
    """
    if category not in CATEGORIES:
        raise ValueError("Неизвестная категория.")
    sources = [Path(source).resolve() for source in inputs]
    paths = list(dict.fromkeys(file for source in sources for file in _scan_source(source)))
    if not paths:
        return 0
    if getattr(device, "ios_udid", ""):
        if category == "Музыка":
            rejected = [source.name for source in sources
                        if source.is_file() and source.suffix.lower() not in AUDIO_EXTENSIONS]
            if rejected:
                raise ValueError("Выберите аудиофайлы: " + ", ".join(rejected[:5]))
            music = [p for p in paths if p.suffix.lower() in AUDIO_EXTENSIONS]
            if not music:
                return 0
            count = ios_import.add_music(device, music, reduce_to, progress, verify_copies)
            if on_library_committed is not None:
                on_library_committed(load_library(device))
            return count
        if category != "Файлы":
            raise RuntimeError("На iOS загрузка доступна в разделах «Музыка» и «Файлы».")
        ios_media.upload(device, paths, progress, _safe_name, verify_copies)
        return len(paths)
    root = _root(device)
    if any(p.is_relative_to(root) for p in paths):
        raise ValueError("Источник уже находится на выбранном iPod.")
    if category == "Файлы":
        target = root / "Files"
        target.mkdir(exist_ok=True)
        copied = []
        try:
            for path in paths:
                progress(f"Копирование: {path.name}")
                destination = _unique_path(target, _safe_name(path.name, "file"))
                shutil.copy2(path, destination)
                copied.append(destination)
        except Exception:
            for destination in copied:
                destination.unlink(missing_ok=True)
            raise
        return len(paths)

    capability = capabilities_for_family_gen(device.model_family, device.generation)
    if category == "Видео" and not capability.supports_video:
        raise RuntimeError("Выбранная модель iPod nano не воспроизводит видео.")
    def accepted(path: Path) -> bool:
        suffix = path.suffix.lower()
        if suffix not in MEDIA_EXTENSIONS:
            return False
        if category == "Видео":
            return suffix in VIDEO_EXTENSIONS
        if category in ("Музыка", "Аудиокниги"):
            return suffix not in VIDEO_EXTENSIONS
        return True

    rejected = [source.name for source in sources if source.is_file() and not accepted(source)]
    if rejected:
        raise ValueError("Файлы не подходят для выбранной категории: " + ", ".join(rejected[:5]))
    paths = [path for path in paths if accepted(path)]
    if not paths:
        raise ValueError("В выбранных папках нет медиафайлов для этой категории.")
    if reduce_to not in (None, 128, 192, 256):
        raise ValueError("Допустимый битрейт: 128, 192 или 256 кбит/с.")

    target_bitrate = reduce_to if category == "Музыка" else None
    # Songs follow iTunes: copy what the iPod plays, otherwise convert.
    plans = {path: ipod_audio.plan_for(path, target_bitrate)
             for path in paths if path.suffix.lower() not in VIDEO_EXTENSIONS}
    converting = any(plan.action != "copy" for plan in plans.values())
    if converting and not find_ffmpeg():
        raise RuntimeError("Для этих форматов нужен ffmpeg.exe в папке bin приложения.")

    db = _database(device)
    executor = SyncExecutor(root, max_workers=1, cache_enabled=False)
    executor._aac_bitrate = target_bitrate or ipod_audio.DEFAULT_AAC_BITRATE
    current = [executor._track_dict_to_info(t) for t in db["mhlt"]]
    known_ids = {t.dbid for t in current}
    new_files: list[Path] = []
    # Filled in completion order; the database keeps the order the user chose.
    uploads: dict[int, tuple] = {}
    artwork_sources: dict[int, str] = {}
    expected_art: set[int] = set()
    uploaded = [0]
    verified = [False]
    cache_context = _aac_cache(uploaded, verified) if converting else nullcontext(None)
    with cache_context as cache:
        def prepare(index: int, path: Path):
            """Worker thread: read tags and build the exact file that goes to the iPod."""
            meta = _read_source(path)
            plan = plans.get(path)
            song = ipod_audio.prepare(path, plan, cache, f"{index:06d}") if plan else None
            return meta, song

        def upload(path: Path, meta, song):
            """Calling thread only: the iPod is written by one thread at a time."""
            meta.is_video = path.suffix.lower() in VIDEO_EXTENSIONS
            meta.is_podcast = category == "Подкасты"
            meta.is_audiobook = category == "Аудиокниги"
            # The category selected by the user is authoritative.
            if category == "Музыка":
                meta.is_video = meta.is_podcast = meta.is_audiobook = False
            if category == "Видео":
                meta.is_podcast = meta.is_audiobook = False
            if category == "Подкасты" and meta.is_video and not capability.supports_video:
                raise RuntimeError("Эта модель не воспроизводит видеоподкасты.")

            if song is not None:
                source = song.file
                transcoded = source != path
                ok, destination, _ = executor._copy_to_ipod(source, False)
            else:
                source = path
                transcode = needs_transcoding(path)
                if transcode and not find_ffmpeg():
                    raise RuntimeError("Для этого формата нужен ffmpeg.exe в папке bin приложения.")
                ok, destination, transcoded = executor._copy_to_ipod(
                    path, transcode, aac_bitrate=ipod_audio.DEFAULT_AAC_BITRATE)
            if not ok or destination is None:
                raise RuntimeError(f"Не удалось добавить {path.name}.")
            try:
                location = ":" + ":".join(destination.relative_to(root).parts)
                info = executor._pc_track_to_info(meta, location, transcoded, destination)
                if song is not None:
                    if song.plan.action == "aac":
                        info.bitrate = song.plan.bitrate
                    info.sound_check = song.sound_check
                    info.filetype_desc = song.filetype_desc
                    for field, value in song.gapless.items():
                        setattr(info, field, value)
                    info.encoder_flag = 1 if source.suffix.lower() == ".mp3" else 0
                while not info.dbid or info.dbid in known_ids:
                    info.dbid = generate_dbid()
            except BaseException:
                # A skipped track must not leave a file the database does not know.
                destination.unlink(missing_ok=True)
                raise
            new_files.append(destination)
            known_ids.add(info.dbid)
            artwork_sources[info.dbid] = str(source)
            if meta.art_hash:
                expected_art.add(info.dbid)
            return info, (info.dbid, location,
                          source if song is not None or not transcoded else None, destination)

        try:
            workers = min(4, os.cpu_count() or 1, len(paths))
            # Leaving this block waits for running conversions, so nothing is
            # still writing into the cache when an error rolls the upload back.
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="iPodAudio") as pool:
                futures = {pool.submit(prepare, index, path): (index, path)
                           for index, path in enumerate(paths, 1)}
                try:
                    # Each file goes to the iPod as soon as it is ready, while
                    # the rest are still being converted.
                    for future in as_completed(futures):
                        index, path = futures[future]
                        try:
                            meta, song = future.result()
                            progress(f"Копирование на iPod {len(uploads) + 1}/{len(paths)}: {path.name}")
                            uploads[index] = upload(path, meta, song)
                        except Exception as exc:
                            choice = on_track_error(path, exc) if on_track_error else ON_ERROR_ROLLBACK
                            if choice == ON_ERROR_SKIP:
                                continue
                            if choice == ON_ERROR_COMMIT:
                                break
                            raise RuntimeError(
                                f"{path.name}: {exc}\nКопирование отменено, файлы, "
                                "скопированные за этот раз, удалены с iPod.") from exc
                    # Stopped early: drop the conversions that have not started.
                    for future in futures:
                        future.cancel()
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise
            new_tracks = [uploads[index][0] for index in sorted(uploads)]
            verification_records = [uploads[index][1] for index in sorted(uploads)]
            if not new_tracks:
                return 0  # every track failed and was skipped: the database stays as it was

            all_tracks = current + new_tracks
            master, playlists, smart = executor._build_and_evaluate_playlists(
                db["mhlt"], all_tracks, db.get("mhlp", []), db.get("mhlp_smart", []))
            progress("Запись базы iPod…")
            _write_database_transaction(root, executor, all_tracks, playlists, smart, master,
                                        pc_file_paths=artwork_sources,
                                        require_art_ids=expected_art)
            uploaded[0] = len(new_tracks)
        except Exception:
            for path in new_files:
                path.unlink(missing_ok=True)
            raise

        # The device database is committed here. Do not roll back its media files.
        try:
            progress("Обновление списка iPod…")
            library = load_library(device)
            if on_library_committed is not None:
                on_library_committed(library)
            _verify_uploaded_files(device, library, verification_records, progress,
                                   compare_bytes=verify_copies)
        except Exception as exc:
            if cache is not None:
                raise UploadVerificationError(
                    f"Медиатека записана, но проверка не завершилась: {exc}. "
                    f"Кэш сохранён: {cache}") from exc
            raise
        verified[0] = True
        return len(new_tracks)


def delete_items(device: DeviceInfo, track_dbids: Iterable[int] = (),
                 raw_paths: Iterable[Path] = (), *, clear: bool = False,
                 progress: Progress = lambda _text: None) -> int:
    """Remove selected entries, or all user content when *clear* is true.

    The library is rewritten first. Media files are removed only after both
    the binary and SQLite databases have been written successfully.
    """
    if getattr(device, "ios_udid", ""):
        requested = {int(dbid) for dbid in track_dbids if dbid is not None}
        paths = (ios_media.library(device)["files"] if clear else
                 list(dict.fromkeys(ios_media._file_path(path) for path in raw_paths)))
        removed = ios_import.delete_music(device, requested, progress, clear=clear) if clear or requested else 0
        if paths:
            ios_media.delete_files(device, paths, progress)
        return removed + len(paths)
    root = _root(device)
    files_root = (root / "Files").resolve()
    music_root = (root / "iPod_Control" / "Music").resolve()
    artwork_root = (root / "iPod_Control" / "Artwork").resolve()
    if any(not path.is_relative_to(root) for path in (files_root, music_root, artwork_root)):
        raise ValueError("Небезопасный путь каталога на iPod.")

    requested = {int(dbid) for dbid in track_dbids if dbid is not None}
    if clear:
        raw = [path for path in files_root.rglob("*") if path.is_file()]
    else:
        raw = [Path(path) for path in raw_paths]
    raw = list(dict.fromkeys(path.resolve() for path in raw))
    for path in raw:
        if not path.is_relative_to(files_root) or not path.is_file():
            raise ValueError("Выбранный файл не находится в разделе «Файлы» iPod.")

    db = _database(device) if clear or requested else None
    removed = []
    remaining = []
    if db is not None:
        for track in db["mhlt"]:
            (removed if clear or track.get("dbid") in requested else remaining).append(track)
        found = {track.get("dbid") for track in removed}
        if requested - found:
            raise ValueError("Список треков изменился. Обновите содержимое iPod.")

    delete_paths = []
    if clear:
        if music_root.is_dir():
            delete_paths = [path for path in music_root.rglob("*") if path.is_file()]
        if artwork_root.is_dir():
            delete_paths.extend(path for path in artwork_root.rglob("*") if path.is_file())
    elif removed:
        kept_locations = {track.get("Location") for track in remaining}
        for track in removed:
            location = track.get("Location", "")
            if location in kept_locations:
                continue
            path = _safe_ipod_file(root, location)
            if not path.is_relative_to(music_root):
                raise ValueError("Трек ссылается на файл вне музыкального каталога iPod.")
            delete_paths.append(path)
    delete_paths = list(dict.fromkeys(delete_paths))

    if db is not None and (removed or clear):
        executor = SyncExecutor(root, max_workers=1, cache_enabled=False)
        infos = [executor._track_dict_to_info(track) for track in remaining]
        master, playlists, smart = executor._build_and_evaluate_playlists(
            db["mhlt"], infos, db.get("mhlp", []), db.get("mhlp_smart", []))
        if clear:
            playlists = []  # Keep the master and built-in smart categories only.
        progress("Обновление базы iPod…")
        _write_database_transaction(root, executor, infos, playlists, smart, master)

    for path in delete_paths + raw:
        if path.is_file():
            progress(f"Удаление: {path.name}")
            path.unlink()
    return len(removed) + len(raw)


def _hash_file(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def create_backup(device: DeviceInfo, chosen_folder: Path,
                  progress: Progress = lambda _text: None) -> Path:
    root = _root(device)
    chosen_folder = Path(chosen_folder).resolve()
    if chosen_folder.is_relative_to(root):
        raise ValueError("Папка бэкапа должна находиться на компьютере.")
    destination = _unique_path(chosen_folder, "iPod-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    files_dir = destination / "files"
    files_dir.mkdir(parents=True)
    manifest = {"format": 1, "device_serial": device.serial, "device_model": device.model_number,
                "created": datetime.now().isoformat(), "files": {}}
    for source in root.rglob("*"):
        if not source.is_file() or source.is_symlink():
            continue
        rel = source.relative_to(root)
        if rel.parts[0] in SYSTEM_DIRS:
            continue
        progress(f"Бэкап: {rel}")
        target = files_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        manifest["files"][rel.as_posix()] = {"size": source.stat().st_size,
                                               "sha256": _hash_file(target)}
    if not manifest["files"]:
        raise RuntimeError("На iPod не найдено файлов для бэкапа.")
    (destination / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return destination


def restore_backup(device: DeviceInfo, backup_folder: Path,
                   progress: Progress = lambda _text: None) -> int:
    root = _root(device)
    backup_folder = Path(backup_folder).resolve()
    if backup_folder.is_relative_to(root):
        raise ValueError("Бэкап не должен находиться на самом iPod.")
    manifest = json.loads((backup_folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != 1 or not isinstance(manifest.get("files"), dict):
        raise ValueError("Папка не содержит совместимый бэкап.")
    if not manifest["files"]:
        raise ValueError("Бэкап пуст; восстановление отменено.")
    if manifest.get("device_serial") and device.serial and manifest["device_serial"] != device.serial:
        raise ValueError("Бэкап принадлежит другому iPod.")
    if manifest.get("device_model") and device.model_number and manifest["device_model"] != device.model_number:
        raise ValueError("Бэкап создан для другой модели iPod.")
    entries = []
    for relative, details in manifest["files"].items():
        rel = Path(relative)
        if rel.is_absolute() or ".." in rel.parts or ":" in relative or not isinstance(details, dict):
            raise ValueError("Небезопасный путь в бэкапе.")
        if rel.parts and rel.parts[0] in SYSTEM_DIRS:
            continue  # older backups may contain Windows system folders
        source = (backup_folder / "files" / rel).resolve()
        target = (root / rel).resolve()
        if not source.is_relative_to(backup_folder / "files") or not target.is_relative_to(root):
            raise ValueError("Небезопасный путь в бэкапе.")
        if not source.is_file() or source.stat().st_size != details.get("size") \
                or _hash_file(source) != details.get("sha256"):
            raise ValueError(f"Файл бэкапа отсутствует или повреждён: {relative}")
        entries.append((source, target, relative))
    for source, target, relative in entries:
        progress(f"Восстановление: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    backed_up = {relative.casefold() for _source, _target, relative in entries}
    for current_dir, directories, filenames in os.walk(root):
        if Path(current_dir) == root:
            directories[:] = [name for name in directories if name not in SYSTEM_DIRS]
        for filename in filenames:
            current = Path(current_dir) / filename
            if current.is_symlink():
                continue
            relative = current.relative_to(root).as_posix()
            # FAT is case-insensitive: an overwritten file keeps its old spelling.
            if relative.casefold() not in backed_up:
                progress(f"Удаление лишнего файла: {relative}")
                current.unlink()
    return len(entries)
