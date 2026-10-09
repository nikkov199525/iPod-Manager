"""Regression tests for export, backup/restore and playlist listing."""

import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import mutagen

import ipod_backend as backend


class ExportTagTests(TestCase):
    def test_wav_export_gets_id3_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "track.wav"
            with wave.open(str(path), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(8000)
                output.writeframes(b"\0\0" * 800)

            backend._write_export_tags(path, {"Title": "Песня", "Artist": "Автор",
                                              "trackNumber": 3, "year": 2001})

            tags = mutagen.File(str(path)).tags
            self.assertEqual(str(tags["TIT2"]), "Песня")
            self.assertEqual(str(tags["TPE1"]), "Автор")
            self.assertEqual(str(tags["TRCK"]), "3")


class BackupRestoreTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "ipod"
        (self.root / "iPod_Control" / "Music" / "F00").mkdir(parents=True)
        (self.root / "iPod_Control" / "Music" / "F00" / "ABCD.mp3").write_bytes(b"audio")
        (self.root / "System Volume Information").mkdir()
        (self.root / "System Volume Information" / "IndexerVolumeGuid").write_bytes(b"guid")
        self.pc = base / "pc"
        self.pc.mkdir()
        self.device = SimpleNamespace(path=str(self.root), serial="", model_number="")

    def tearDown(self):
        self._tmp.cleanup()

    def test_backup_skips_system_folders_and_restore_keeps_them(self):
        with patch.object(backend, "_root", return_value=self.root.resolve()):
            backup = backend.create_backup(self.device, self.pc)
            self.assertFalse((backup / "files" / "System Volume Information").exists())
            backend.restore_backup(self.device, backup)
        self.assertTrue((self.root / "System Volume Information" / "IndexerVolumeGuid").is_file())

    def test_restore_does_not_delete_file_with_other_letter_case(self):
        with patch.object(backend, "_root", return_value=self.root.resolve()):
            backup = backend.create_backup(self.device, self.pc)
            music = self.root / "iPod_Control" / "Music" / "F00"
            (music / "ABCD.mp3").rename(music / "abcd.MP3")
            backend.restore_backup(self.device, backup)
        self.assertEqual([p.read_bytes() for p in music.iterdir()], [b"audio"])


class PlaylistTests(TestCase):
    def test_playlists_with_equal_names_are_kept_apart(self):
        db = {"mhlt": [{"trackID": 1, "dbid": 11}, {"trackID": 2, "dbid": 22}],
              "mhlp": [{"Title": "iPod", "isMaster": True, "playlistID": 1},
                       {"Title": "Mix", "playlistID": 2, "items": [{"trackID": 1}]},
                       {"Title": "Mix", "playlistID": 3, "items": [{"trackID": 2}]}]}
        with patch.object(backend, "_database", return_value=db):
            library = backend.load_library(SimpleNamespace())
        self.assertEqual(library["playlists"], {"Mix": {11}, "Mix (2)": {22}})
