"""Checks for the AAC path used by the file manager's bitrate selector."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mutagen import File as MutagenFile

from ipod_backend import _can_copy_at_bitrate, _prepare_aac
from SyncEngine.sync_executor import SyncExecutor
from SyncEngine.transcoder import find_ffmpeg


@unittest.skipUnless(find_ffmpeg(), "Bundled FFmpeg is required")
class AudioQualityTests(unittest.TestCase):
    def test_damaged_mp3_packet_does_not_abort_aac_preparation(self):
        ffmpeg = find_ffmpeg()
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "damaged.mp3"
            encoded = Path(temp) / "converted.m4a"
            subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "sine=duration=4", "-c:a", "libmp3lame",
                 "-b:a", "192k", "-y", str(source)],
                check=True, capture_output=True,
            )
            contents = bytearray(source.read_bytes())
            midpoint = len(contents) // 2
            contents[midpoint:midpoint + 800] = b"\x00" * 800
            source.write_bytes(contents)

            sound_check = _prepare_aac(source, encoded, 128)
            self.assertGreater(sound_check, 0)
            self.assertTrue(encoded.is_file())
            subprocess.run(
                [ffmpeg, "-v", "error", "-xerror", "-i", str(encoded),
                 "-f", "null", "-"], check=True, capture_output=True,
            )

    def test_existing_low_bitrate_audio_is_not_reencoded(self):
        ffmpeg = find_ffmpeg()
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for extension, encoder in (("mp3", "libmp3lame"), ("m4a", "aac")):
                low = folder / f"low.{extension}"
                high = folder / f"high.{extension}"
                for output, bitrate in ((low, "96k"), (high, "192k")):
                    subprocess.run(
                        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                         "-i", "sine=duration=2:sample_rate=44100", "-c:a", encoder,
                         "-b:a", bitrate, "-y", str(output)],
                        check=True, capture_output=True,
                    )
                self.assertTrue(_can_copy_at_bitrate(low, 128))
                self.assertFalse(_can_copy_at_bitrate(high, 128))

    def test_aac_is_stereo_48000_and_sound_check_tracks_loudness(self):
        ffmpeg = find_ffmpeg()
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            values = []
            for index, gain in enumerate(("1", "0.1")):
                source = folder / f"tone{index}.wav"
                encoded = folder / f"tone{index}.m4a"
                subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                     "-i", "sine=frequency=440:duration=2:sample_rate=96000",
                     "-af", f"volume={gain}", "-ac", "6", "-y", str(source)],
                    check=True, capture_output=True,
                )
                values.append(_prepare_aac(source, encoded, 128))
                audio = MutagenFile(encoded)
                # 96 kHz is reduced to 48 kHz (not 44.1) to avoid a fractional resampling ratio.
                self.assertEqual(audio.info.sample_rate, 48000)
                self.assertEqual(audio.info.channels, 2)
                self.assertIn("mp4a.40.2", audio.info.codec)
                subprocess.run(
                    [ffmpeg, "-v", "error", "-xerror", "-i", str(encoded),
                     "-f", "null", "-"], check=True, capture_output=True,
                )

            self.assertGreater(values[0], values[1] * 5)

    def test_new_aac_does_not_inherit_source_gapless_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source.mp3"
            encoded = Path(temp) / "encoded.m4a"
            ffmpeg = find_ffmpeg()
            subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "sine=duration=1:sample_rate=96000", "-c:a", "libmp3lame",
                 "-y", str(source)], check=True, capture_output=True,
            )
            _prepare_aac(source, encoded, 128)
            pc_track = SimpleNamespace(
                path=str(source), extension=".mp3", title="test", artist="artist",
                album="album", album_artist=None, genre=None, year=None,
                track_number=None, disc_number=None, rating=None, size=source.stat().st_size,
                duration_ms=1000, bitrate=192, sample_rate=96000, pregap=576,
                postgap=1440, sample_count=96000, gapless_data=42,
            )
            executor = SyncExecutor.__new__(SyncExecutor)
            executor._aac_bitrate = 128
            info = executor._pc_track_to_info(
                pc_track, ":iPod_Control:Music:F00:encoded.m4a", True, encoded,
            )
            self.assertEqual(info.sample_rate, 48000)
            self.assertEqual(info.pregap, 0)
            self.assertEqual(info.postgap, 0)
            self.assertEqual(info.sample_count, 0)
            self.assertEqual(info.gapless_track_flag, 0)


if __name__ == "__main__":
    unittest.main()
