"""Uploaded songs must match what iTunes would put on a nano 6/7."""

import sqlite3
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.mp4 import MP4

import ipod_audio
from iTunesDB_Writer.mhit_writer import TrackInfo
from SQLiteDB_Writer.library_writer import write_library_itdb
from SyncEngine.transcoder import find_ffmpeg


def _make(ffmpeg, path, *options, source="sine=frequency=440:duration=3:sample_rate=44100"):
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", source,
                    *options, "-y", str(path)], check=True, capture_output=True)


def _pcm(ffmpeg, path):
    return subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-f", "s16le", "-"],
                          check=True, capture_output=True).stdout


@unittest.skipUnless(find_ffmpeg(), "Bundled FFmpeg is required")
class ITunesParityTests(unittest.TestCase):
    def setUp(self):
        self.ffmpeg = find_ffmpeg()
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_lame_mp3_gets_itunes_gapless_values(self):
        path = self.folder / "vbr.mp3"
        _make(self.ffmpeg, path, "-ac", "2", "-c:a", "libmp3lame", "-q:a", "2")
        gapless = ipod_audio.gapless_info(path)
        self.assertEqual(gapless["pregap"], 576)
        self.assertEqual(gapless["sample_count"], 3 * 44100)
        self.assertGreater(gapless["gapless_data"], 0)
        self.assertEqual(gapless["gapless_track_flag"], 1)

    def test_compatible_files_are_copied_and_lossless_or_high_bitrate_converted(self):
        low = self.folder / "low.mp3"
        high = self.folder / "high.mp3"
        lossless = self.folder / "song.flac"
        adts = self.folder / "raw.aac"
        _make(self.ffmpeg, low, "-c:a", "libmp3lame", "-b:a", "128k")
        _make(self.ffmpeg, high, "-c:a", "libmp3lame", "-b:a", "320k")
        _make(self.ffmpeg, lossless, "-c:a", "flac")
        _make(self.ffmpeg, adts, "-c:a", "aac", "-f", "adts")
        self.assertEqual(ipod_audio.plan_for(low, 192).action, "copy")
        self.assertEqual(ipod_audio.plan_for(high, 192), ipod_audio.Plan("aac", 192))
        self.assertEqual(ipod_audio.plan_for(high, None).action, "copy")
        self.assertEqual(ipod_audio.plan_for(lossless, 256), ipod_audio.Plan("aac", 256))
        self.assertEqual(ipod_audio.plan_for(lossless, None).action, "alac")
        self.assertEqual(ipod_audio.plan_for(adts, None).action, "remux")

    def test_cd_quality_lossless_stays_bit_exact(self):
        source = self.folder / "cd.wav"
        _make(self.ffmpeg, source, "-ac", "2", "-c:a", "pcm_s16le")
        song = ipod_audio.prepare(source, ipod_audio.Plan("alac"), self.folder, "out")
        self.assertEqual(MutagenFile(song.file).info.codec, "alac")
        self.assertEqual(_pcm(self.ffmpeg, source), _pcm(self.ffmpeg, song.file))
        self.assertEqual(song.gapless["sample_count"], 3 * 44100)

    def test_hires_lossless_is_reduced_to_what_the_ipod_plays(self):
        source = self.folder / "hires.flac"
        _make(self.ffmpeg, source, "-ac", "6", "-c:a", "flac", "-sample_fmt", "s32",
              source="sine=frequency=1000:duration=1:sample_rate=96000")
        song = ipod_audio.prepare(source, ipod_audio.plan_for(source, None), self.folder, "out")
        info = MutagenFile(song.file).info
        self.assertEqual((info.codec, info.sample_rate, info.bits_per_sample, info.channels),
                         ("alac", 48000, 16, 2))

    def test_converted_aac_carries_exact_gapless_info(self):
        source = self.folder / "song.flac"
        _make(self.ffmpeg, source, "-c:a", "flac")
        song = ipod_audio.prepare(source, ipod_audio.Plan("aac", 128), self.folder, "out")
        self.assertEqual(song.gapless["sample_count"], 3 * 44100)
        self.assertGreater(song.gapless["pregap"], 0)
        smpb = bytes(MP4(song.file).tags["----:com.apple.iTunes:iTunSMPB"][0]).split()
        self.assertEqual(int(smpb[3], 16), 3 * 44100)

    def test_itunes_sound_check_tag_wins_over_measurement(self):
        source = self.folder / "tagged.m4a"
        _make(self.ffmpeg, source, "-c:a", "aac")
        from mutagen.mp4 import MP4FreeForm
        media = MP4(source)
        media["----:com.apple.iTunes:iTunNORM"] = [MP4FreeForm(
            b" 000004D2 000004D2 00000000 00000000 00000000 00000000 00007FFF 00007FFF 00000000 00000000")]
        media.save()
        self.assertEqual(ipod_audio.sound_check(source, source), 0x4D2)


class AppleEncoderTests(unittest.TestCase):
    def tearDown(self):
        ipod_audio.find_apple_aac.cache_clear()

    def test_qaac_without_local_apple_libraries_is_not_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "bin").mkdir()
            (Path(tmp) / "bin" / "qaac64.exe").write_bytes(b"MZ")
            ipod_audio.find_apple_aac.cache_clear()
            with unittest.mock.patch.object(ipod_audio, "_program_dir", return_value=Path(tmp)):
                self.assertIsNone(ipod_audio.find_apple_aac())

    @unittest.skipUnless((ipod_audio._program_dir() / "bin" / "QTfiles64" / "CoreAudioToolbox.dll").is_file(),
                         "Local Apple libraries are not installed")
    def test_apple_libraries_load_only_from_the_program_folder(self):
        ipod_audio.find_apple_aac.cache_clear()
        qaac = ipod_audio.find_apple_aac()
        self.assertIsNotNone(qaac)
        folder = str(ipod_audio._program_dir() / "bin" / "QTfiles64")
        self.assertEqual(qaac[1]["PATH"].split(";")[0], folder)
        self.assertNotIn("itunes", qaac[1]["PATH"].lower())


class SQLiteGaplessTests(unittest.TestCase):
    def _row(self, **fields):
        track = TrackInfo(title="t", location=":iPod_Control:Music:F00:A.mp3", size=1,
                          length=3000, filetype="mp3", bitrate=192, sample_rate=44100,
                          dbid=123, **fields)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Library.itdb"
            write_library_itdb(str(path), [track])
            with sqlite3.connect(path) as db:
                row = db.execute(
                    "SELECT duration, gapless_heuristic_info, gapless_encoding_delay, "
                    "gapless_encoding_drain, gapless_last_frame_resynch FROM avformat_info").fetchone()
            db.close()
        return row

    def test_mp3_gapless_matches_itunes_row(self):
        self.assertEqual(self._row(pregap=576, postgap=2880, sample_count=9425664,
                                   gapless_data=6224207, gapless_track_flag=1),
                         (9425664, 1, 576, 2880, 6224207))

    def test_incomplete_gapless_data_is_not_used(self):
        self.assertEqual(self._row(sample_count=132300, gapless_track_flag=1),
                         (132300, 0, 0, 0, 0))


if __name__ == "__main__":
    unittest.main()
