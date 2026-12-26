"""Prepare songs for iPod nano 6/7 the way iTunes does.

* Compatible MP3/AAC/ALAC files are copied byte for byte.
* With "Convert higher bit rate songs" (a reduce-to bitrate) lossless songs and
  songs above the bitrate become AAC; others are copied unchanged.
* The iPod plays lossless audio only up to 16 bit / 48 kHz stereo, so higher
  resolution sources become ALAC within that limit (iTunes refuses them).
* AAC is encoded by Apple's own encoder via qaac, but only with the
  CoreAudioToolbox copy in bin/QTfiles64 (never an installed iTunes);
  otherwise FFmpeg encodes.
* Gapless fields follow iTunes: LAME delay/padding plus the frame walk used by
  gtkpod for MP3, iTunSMPB (or the MP4 edit list) for AAC.
* Sound Check uses the iTunNORM tag written by iTunes, or a loudness scan.
"""

from __future__ import annotations

import functools
import os
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from SyncEngine.pc_library import _parse_itunnorm, compute_sound_check
from SyncEngine.transcoder import copy_metadata, find_ffmpeg


LOSSLESS_EXTENSIONS = {".flac", ".wav", ".aif", ".aiff"}
AAC_CODECS = ("mp4a.40.2", "mp4a.40.5")  # AAC-LC and HE-AAC
MAX_RATE = 48000
DEFAULT_AAC_BITRATE = 256  # iTunes Plus, iTunes' default import setting
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_SMPB_KEY = "----:com.apple.iTunes:iTunSMPB"
_NORM_KEY = "----:com.apple.iTunes:iTunNORM"


@dataclass
class AudioProps:
    codec: str
    bitrate: int  # kbit/s
    rate: int
    channels: int
    bits: int  # 0 for lossy formats


@dataclass
class Plan:
    action: str  # "copy", "aac", "alac" or "remux"
    bitrate: int | None = None


@dataclass
class Prepared:
    file: Path
    plan: Plan
    sound_check: int
    gapless: dict
    filetype_desc: str


def probe(path: Path) -> AudioProps | None:
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(path)
        info = audio.info if audio is not None else None
    except Exception:
        return None
    if info is None:
        return None
    suffix = path.suffix.lower()
    codec = getattr(info, "codec", "") or ("mp3" if suffix == ".mp3" else suffix.lstrip("."))
    return AudioProps(codec=str(codec),
                      bitrate=round((getattr(info, "bitrate", 0) or 0) / 1000),
                      rate=getattr(info, "sample_rate", 0) or 0,
                      channels=getattr(info, "channels", 0) or 0,
                      bits=getattr(info, "bits_per_sample", 0) or 0)


def _playable_lossy(path: Path, props: AudioProps | None) -> bool:
    suffix = path.suffix.lower()
    if props is None or not (8000 <= props.rate <= MAX_RATE and 1 <= props.channels <= 2):
        return False
    if suffix == ".mp3":
        return True
    if suffix in (".m4a", ".m4b"):
        return props.codec in AAC_CODECS
    return suffix == ".aac"  # ADTS needs an MP4 container, see "remux"


def _is_lossless(path: Path, props: AudioProps | None) -> bool:
    return path.suffix.lower() in LOSSLESS_EXTENSIONS or bool(props and props.codec == "alac")


def plan_for(path: Path, reduce_to: int | None) -> Plan:
    """Choose what iTunes would do with *path* for a nano 6/7."""
    suffix = path.suffix.lower()
    if suffix == ".m4p":
        return Plan("copy")  # protected purchases cannot be converted
    props = probe(path)
    if _is_lossless(path, props):
        if reduce_to:
            return Plan("aac", reduce_to)
        if (suffix in (".m4a", ".m4b") and props is not None and props.bits <= 16
                and 0 < props.rate <= MAX_RATE and 1 <= props.channels <= 2):
            return Plan("copy")
        return Plan("alac")
    if _playable_lossy(path, props) and (not reduce_to or 0 < props.bitrate <= reduce_to):
        return Plan("remux" if suffix == ".aac" else "copy")
    return Plan("aac", reduce_to or DEFAULT_AAC_BITRATE)


def can_copy_at_bitrate(source: Path, bitrate: int) -> bool:
    return plan_for(source, bitrate).action in ("copy", "remux")


# ── Encoders ────────────────────────────────────────────────────────────

def _program_dir() -> Path:
    return (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent)


# Apple libraries qaac needs; they must come from bin\QTfiles64, never from an
# installed iTunes or Apple Application Support.
APPLE_DLLS = {"coreaudiotoolbox.dll", "corefoundation.dll", "asl.dll", "objc.dll",
              "libdispatch.dll", "libicuin.dll", "libicuuc.dll"}


def _loaded_modules(pid: int) -> list[str]:
    """Full paths of the DLLs loaded into a running process (Windows)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x0400 | 0x0010, False, pid)  # query + read
    if not handle:
        return []
    try:
        modules = (wintypes.HMODULE * 1024)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcessModulesEx(handle, modules, ctypes.sizeof(modules),
                                          ctypes.byref(needed), 3):
            return []
        paths = []
        for module in modules[:needed.value // ctypes.sizeof(wintypes.HMODULE)]:
            name = ctypes.create_unicode_buffer(1024)
            if psapi.GetModuleFileNameExW(handle, ctypes.c_void_p(module), name, 1024):
                paths.append(name.value)
        return paths
    finally:
        kernel32.CloseHandle(handle)


def _uses_only_local_apple_dlls(exe: Path, folder: Path, env: dict) -> bool:
    """Start qaac and check where its Apple libraries were actually loaded from."""
    process = subprocess.Popen([str(exe), "--silent", "-o", os.devnull, "-"],
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, env=env, creationflags=_NO_WINDOW)
    try:
        apple = []
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and process.poll() is None:
            apple = [Path(p) for p in _loaded_modules(process.pid)
                     if Path(p).name.lower() in APPLE_DLLS]
            if len(apple) == len(APPLE_DLLS):
                break
            time.sleep(0.1)
        local = folder.resolve()
        return (len(apple) == len(APPLE_DLLS)
                and all(p.resolve().parent == local for p in apple))
    finally:
        process.kill()
        process.wait()


@functools.cache
def find_apple_aac() -> tuple[str, dict] | None:
    """qaac with Apple's encoder taken only from bin\\QTfiles64.

    Returns None (FFmpeg encodes instead) unless every Apple library that qaac
    loads comes from that folder next to it.
    """
    if sys.platform != "win32":
        return None
    exe = _program_dir() / "bin" / "qaac64.exe"
    folder = exe.parent / "QTfiles64"
    if not exe.is_file() or not (folder / "CoreAudioToolbox.dll").is_file():
        return None
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    env = dict(os.environ)
    # Nothing but the local folder and Windows itself on the DLL search path.
    env["PATH"] = os.pathsep.join([str(folder), str(system / "System32"), str(system)])
    try:
        check = subprocess.run([str(exe), "--check"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30,
                               env=env, creationflags=_NO_WINDOW)
        if check.returncode != 0 or "CoreAudioToolbox" not in check.stdout + check.stderr:
            return None
        if not _uses_only_local_apple_dlls(exe, folder, env):
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return str(exe), env


def _target_format(props: AudioProps | None) -> tuple[int, int]:
    rate = props.rate if props and props.rate else 44100
    if rate > MAX_RATE:
        rate = 44100 if rate % 44100 == 0 else 48000
    channels = min(props.channels, 2) if props and props.channels else 2
    return rate, channels


def _decode_options(props: AudioProps | None, sample_format: str | None = None) -> list[str]:
    """FFmpeg output options: first audio stream, <=48 kHz, <=2 channels."""
    rate, channels = _target_format(props)
    filters = []
    if not props or props.rate != rate or sample_format:
        # High quality resampling; triangular high-pass dither when the
        # word length shrinks (e.g. 24-bit FLAC to 16-bit ALAC).
        option = f"aresample=osr={rate}:filter_size=64:phase_shift=12:cutoff=0.97"
        if sample_format:
            option += f":osf={sample_format}:dither_method=triangular_hp"
        filters = ["-af", option]
    return ["-map", "0:a:0", "-vn", "-sn", "-dn", *filters, "-ac", str(channels)]


def _run(command: list[str], source: Path) -> None:
    run = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=3600, creationflags=_NO_WINDOW)
    if run.returncode:
        raise RuntimeError(f"FFmpeg не смог преобразовать {source.name}: {run.stderr[-500:]}")


def _encode_apple_aac(ffmpeg: str, qaac: tuple[str, dict], source: Path,
                      encoded: Path, props: AudioProps | None, bitrate: int) -> None:
    exe, env = qaac
    decode = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(source),
              *_decode_options(props), "-c:a", "pcm_f32le", "-f", "wav", "-"]
    # Constrained VBR at the highest quality, as iTunes' AAC encoder settings.
    encode = [exe, "--silent", "--ignorelength", "--cvbr", str(bitrate), "--quality", "2",
              "-o", str(encoded), "-"]
    with tempfile.TemporaryFile() as decode_errors, tempfile.TemporaryFile() as encode_errors:
        producer = subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=decode_errors,
                                    creationflags=_NO_WINDOW)
        try:
            consumer = subprocess.Popen(encode, stdin=producer.stdout, stdout=subprocess.DEVNULL,
                                        stderr=encode_errors, env=env, creationflags=_NO_WINDOW)
        finally:
            producer.stdout.close()
        try:
            consumer.wait(timeout=3600)
            producer.wait(timeout=60)
        except subprocess.TimeoutExpired:
            consumer.kill()
            producer.kill()
            raise RuntimeError(f"Кодирование {source.name} заняло слишком много времени.")
        if producer.returncode or consumer.returncode:
            decode_errors.seek(0)
            encode_errors.seek(0)
            message = (decode_errors.read() + encode_errors.read()).decode("utf-8", "replace")
            raise RuntimeError(f"Не удалось закодировать {source.name} в AAC: {message[-500:]}")


def _encode(source: Path, encoded: Path, plan: Plan, props: AudioProps | None) -> None:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("Для преобразования поместите ffmpeg.exe в папку bin приложения.")
    head = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    if plan.action == "remux":
        _run(head + ["-map", "0:a:0", "-c:a", "copy", "-f", "mp4", str(encoded)], source)
    elif plan.action == "alac":
        _run(head + _decode_options(props, "s16p") + ["-c:a", "alac", "-f", "ipod", str(encoded)], source)
    elif plan.action == "aac":
        qaac = find_apple_aac()
        if qaac:
            _encode_apple_aac(ffmpeg, qaac, source, encoded, props, plan.bitrate)
        else:
            _run(head + _decode_options(props) + ["-c:a", "aac", "-b:a", f"{plan.bitrate}k",
                                                  "-f", "ipod", str(encoded)], source)
    else:
        raise ValueError(plan.action)
    if not encoded.is_file():
        raise RuntimeError(f"Не удалось подготовить {source.name}.")


def _embed_cover(source: Path, encoded: Path) -> None:
    from ArtworkDB_Writer.art_extractor import extract_art

    cover = extract_art(str(source))
    if not cover:
        return
    try:
        from io import BytesIO
        from mutagen.mp4 import MP4, MP4Cover

        if cover.startswith(b"\x89PNG\r\n\x1a\n"):
            image_format = MP4Cover.FORMAT_PNG
        elif cover.startswith(b"\xff\xd8"):
            image_format = MP4Cover.FORMAT_JPEG
        else:
            from PIL import Image
            image = Image.open(BytesIO(cover)).convert("RGB")
            output = BytesIO()
            image.save(output, format="JPEG", quality=95)
            cover = output.getvalue()
            image_format = MP4Cover.FORMAT_JPEG
        media = MP4(str(encoded))
        if media.tags is None:
            media.add_tags()
        media["covr"] = [MP4Cover(cover, imageformat=image_format)]
        media.save()
    except Exception as exc:
        raise RuntimeError(f"Не удалось сохранить обложку для {source.name}: {exc}") from exc


# ── Gapless ─────────────────────────────────────────────────────────────

NO_GAPLESS = {"pregap": 0, "postgap": 0, "sample_count": 0, "gapless_data": 0,
              "gapless_track_flag": 0}

_MP3_BITRATES = {
    3: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),  # MPEG-1
    2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),     # MPEG-2/2.5
}
_MP3_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _mp3_frame(data: bytes | memoryview, offset: int) -> tuple[int, int] | None:
    """Return (frame length, samples per frame) of a Layer III header."""
    if offset + 4 > len(data) or data[offset] != 0xFF or data[offset + 1] & 0xE0 != 0xE0:
        return None
    version = (data[offset + 1] >> 3) & 3
    layer = (data[offset + 1] >> 1) & 3
    index = data[offset + 2] >> 4
    rate_index = (data[offset + 2] >> 2) & 3
    padding = (data[offset + 2] >> 1) & 1
    if version == 1 or layer != 1 or index in (0, 15) or rate_index == 3:
        return None
    rate = _MP3_RATES[version][rate_index]
    if version == 3:
        return 144000 * _MP3_BITRATES[3][index] // rate + padding, 1152
    return 72000 * _MP3_BITRATES[2][index] // rate + padding, 576


def _crc16(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _lame_delay_padding(frame: bytes) -> tuple[int, int] | None:
    """Encoder delay and padding from a Xing/Info frame's LAME tag."""
    for marker in (b"Xing", b"Info"):
        start = frame.find(marker)
        if start >= 0:
            break
    else:
        return None
    flags = struct.unpack(">I", frame[start + 4:start + 8])[0]
    tag = start + 8 + 4 * bool(flags & 1) + 4 * bool(flags & 2) + 100 * bool(flags & 4) + 4 * bool(flags & 8)
    if len(frame) < tag + 36:
        return None
    lame = frame[tag:tag + 36]
    # The tag CRC covers the first 190 bytes of the frame; in short (mono,
    # MPEG-2) frames encoders count the bytes before the CRC, zero-padded.
    before = frame[:tag + 0x22]
    if struct.unpack(">H", lame[0x22:0x24])[0] not in (
            _crc16(before), _crc16(before.ljust(190, b"\0")), _crc16(frame[:190])):
        return None
    delay = (lame[0x15] << 4) | (lame[0x16] >> 4)
    padding = ((lame[0x16] & 0x0F) << 8) | lame[0x17]
    return delay, padding


def mp3_gapless(path: Path) -> dict:
    """iTunes values for a LAME MP3 (the algorithm of gtkpod's mp3file.c)."""
    try:
        data = path.read_bytes()
    except OSError:
        return dict(NO_GAPLESS)
    offset = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
        offset = 10 + size + (10 if data[5] & 0x10 else 0)
    # The first frame is the one followed by another valid frame header.
    while offset < len(data):
        frame = _mp3_frame(data, offset)
        if frame and _mp3_frame(data, offset + frame[0]):
            break
        offset += 1
    else:
        return dict(NO_GAPLESS)
    first_length, samples_per_frame = frame
    first = data[offset:offset + first_length]
    lame = _lame_delay_padding(first)
    if lame is None:
        return dict(NO_GAPLESS)  # no LAME header: iTunes leaves it non-gapless
    pregap, postgap = lame
    vbr = b"Xing" in first[:64]
    total_size = first_length
    position = offset + first_length
    last = []
    frames = 0
    while (frame := _mp3_frame(data, position)) is not None and position + frame[0] <= len(data):
        last.append(frame[0])
        if len(last) > 8:
            last.pop(0)
        total_size += frame[0]
        frames += 1
        position += frame[0]
    if not vbr:
        frames += 1  # iTunes counts one more frame for CBR files
    gapless_data = total_size - sum(last)
    sample_count = frames * samples_per_frame - pregap - postgap
    if not (pregap and postgap and sample_count > 0 and gapless_data > 0):
        return dict(NO_GAPLESS)
    return {"pregap": pregap, "postgap": postgap, "sample_count": sample_count,
            "gapless_data": gapless_data, "gapless_track_flag": 1}


def _mp4_boxes(data: bytes, start: int, end: int, found: dict) -> None:
    containers = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}
    while start + 8 <= end:
        size, kind = struct.unpack(">I4s", data[start:start + 8])
        header = 8
        if size == 1:
            size = struct.unpack(">Q", data[start + 8:start + 16])[0]
            header = 16
        elif size == 0:
            size = end - start
        if size < header:
            return
        body = start + header
        if kind in containers:
            if kind == b"trak" and "stts" in found:
                return  # first track only
            _mp4_boxes(data, body, start + size, found)
        elif kind in (b"mvhd", b"mdhd", b"elst", b"stts") and kind.decode() not in found:
            found[kind.decode()] = data[body:start + size]
        start += size


def _mp4_timing(path: Path) -> tuple[int, int, int] | None:
    """(priming samples, real samples, frames) from the MP4 sample tables."""
    data = path.read_bytes()
    found: dict = {}
    _mp4_boxes(data, 0, len(data), found)
    if "stts" not in found or "mdhd" not in found:
        return None

    def timescale(box: bytes) -> int:
        return struct.unpack(">I", box[20:24] if box[0] == 1 else box[12:16])[0]

    stts = found["stts"]
    entries = struct.unpack(">I", stts[4:8])[0]
    frames = total = 0
    for index in range(entries):
        count, delta = struct.unpack(">II", stts[8 + index * 8:16 + index * 8])
        frames += count
        total += count * delta
    priming, real = 0, total
    elst = found.get("elst")
    if elst and struct.unpack(">I", elst[4:8])[0] >= 1:
        if elst[0] == 1:
            duration, media_time = struct.unpack(">Qq", elst[8:24])
        else:
            duration, media_time = struct.unpack(">Ii", elst[8:16])
        if media_time > 0:
            priming = media_time
            real = total - priming
            if "mvhd" in found and timescale(found["mvhd"]) == timescale(found["mdhd"]):
                real = min(real, duration)
    return priming, real, frames


def write_smpb(path: Path, gapless: dict) -> None:
    from mutagen.mp4 import MP4, MP4FreeForm

    value = (f" 00000000 {gapless['pregap']:08X} {gapless['postgap']:08X} "
             f"{gapless['sample_count']:016X}" + " 00000000" * 8)
    media = MP4(str(path))
    if media.tags is None:
        media.add_tags()
    media[_SMPB_KEY] = [MP4FreeForm(value.encode("ascii"))]
    media.save()


def mp4_gapless(path: Path) -> dict:
    try:
        from mutagen.mp4 import MP4

        media = MP4(path)
        codec = media.info.codec
        smpb = (media.tags or {}).get(_SMPB_KEY)
        timing = _mp4_timing(path)
    except Exception:
        return dict(NO_GAPLESS)
    if codec == "alac":
        if not timing or timing[1] <= 0:
            return dict(NO_GAPLESS)
        return {**NO_GAPLESS, "sample_count": timing[1], "gapless_track_flag": 1}
    if codec != "mp4a.40.2":
        return dict(NO_GAPLESS)
    if smpb:
        try:
            fields = bytes(smpb[0]).decode("ascii").split()
            pregap, postgap, samples = int(fields[1], 16), int(fields[2], 16), int(fields[3], 16)
        except (ValueError, IndexError):
            return dict(NO_GAPLESS)
    elif timing and timing[0] > 0:
        pregap, samples = timing[0], timing[1]
        postgap = timing[2] * 1024 - pregap - samples
    else:
        return dict(NO_GAPLESS)
    if pregap <= 0 or samples <= 0 or postgap < 0:
        return dict(NO_GAPLESS)
    return {**NO_GAPLESS, "pregap": pregap, "postgap": postgap,
            "sample_count": samples, "gapless_track_flag": 1}


def gapless_info(path: Path) -> dict:
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        return mp3_gapless(path)
    if suffix in (".m4a", ".m4b", ".m4p"):
        return mp4_gapless(path)
    return dict(NO_GAPLESS)


# ── Sound Check ─────────────────────────────────────────────────────────

def itunnorm(path: Path) -> int:
    """Sound Check value that iTunes stored in the file, if any."""
    try:
        from mutagen import File as MutagenFile

        tags = MutagenFile(path).tags
    except Exception:
        return 0
    if not tags:
        return 0
    try:
        if _NORM_KEY in tags:
            return _parse_itunnorm(bytes(tags[_NORM_KEY][0]).decode("ascii", "replace"))
        for frame in getattr(tags, "getall", lambda _key: [])("COMM"):
            if frame.desc == "iTunNORM" and frame.text:
                return _parse_itunnorm(str(frame.text[0]))
    except Exception:
        pass
    return 0


def sound_check(source: Path, measured: Path) -> int:
    """iTunes' own value, else measure the audio that goes to the iPod."""
    value = itunnorm(source)
    if value:
        return value
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return 0
    value = compute_sound_check(str(measured), ffmpeg)
    if not value:
        raise RuntimeError(f"Не удалось измерить громкость для {source.name}.")
    return value


# ── Whole preparation ───────────────────────────────────────────────────

def _filetype_desc(path: Path) -> str:
    if path.suffix.lower() == ".mp3":
        return "MPEG audio file"
    props = probe(path)
    if props and props.codec == "alac":
        return "Apple Lossless audio file"
    return "AAC audio file"


def prepare(source: Path, plan: Plan, cache: Path | None, name: str, *,
            measure_sound_check: bool = True) -> Prepared:
    """Return the exact file that goes to the iPod and its iTunes metadata."""
    if plan.action == "copy":
        target = source
    else:
        if cache is None:
            raise RuntimeError("Для преобразования нужен временный кэш.")
        target = cache / f"{name}.m4a"
        _encode(source, target, plan, probe(source))
        gapless = gapless_info(target)  # read before tags are rewritten
        copy_metadata(source, target)
        _embed_cover(source, target)
        if gapless["gapless_track_flag"] and gapless["pregap"]:
            write_smpb(target, gapless)
    return Prepared(file=target, plan=plan,
                    sound_check=sound_check(source, target) if measure_sound_check else 0,
                    gapless=gapless_info(target), filetype_desc=_filetype_desc(target))
