import io
import ctypes
import plistlib
import sqlite3
import struct
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import ipod_backend as backend
import ios_media
import ios_usb
import ios_import
from device_info import DeviceInfo


class IOSDeviceTests(unittest.TestCase):
    def setUp(self):
        self.device = DeviceInfo(ios_udid="test", path="ios://test", model_family="iPod touch 4")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(ios_import, "_journal_path", return_value=self.root / "pending.plist"))
        self.afc = self.enterContext(patch("ios_media.connect")).return_value.__enter__.return_value
        self.afc.space.return_value = (8000, 4000)
        self.afc.listdir.return_value = []
        self.afc.stat.side_effect = FileNotFoundError

    def test_ios6_library_and_export(self):
        database = self.root / "library.db"
        with closing(sqlite3.connect(database)) as db:
            db.executescript("""
                CREATE TABLE item(item_pid INTEGER, title TEXT, base_location_id INTEGER,
                                  item_artist_pid INTEGER, album_pid INTEGER);
                CREATE TABLE item_extra(item_pid INTEGER, location TEXT);
                CREATE TABLE base_location(base_location_id INTEGER, path TEXT);
                CREATE TABLE item_artist(item_artist_pid INTEGER, item_artist TEXT);
                CREATE TABLE album(album_pid INTEGER, album TEXT);
                CREATE TABLE container(container_pid INTEGER, name TEXT);
                CREATE TABLE container_item(container_pid INTEGER, item_pid INTEGER);
                INSERT INTO item VALUES(1, 'Track', 2, 3, 4);
                INSERT INTO item_extra VALUES(1, 'ABCD.m4a');
                INSERT INTO base_location VALUES(2, '/private/var/mobile/Media/iTunes_Control/Music/F00');
                INSERT INTO item_artist VALUES(3, 'Artist');
                INSERT INTO album VALUES(4, 'Album');
                INSERT INTO container VALUES(5, 'Playlist');
                INSERT INTO container_item VALUES(5, 1);
            """)
        media = "/iTunes_Control/Music/F00/ABCD.m4a"
        data = {ios_media.ITUNES + "/MediaLibrary.sqlitedb": database.read_bytes(), media: b"media"}
        self.afc.download.side_effect = lambda path, out: out.write(data[path])
        library = backend.load_library(self.device)
        self.assertEqual(library["playlists"], {"Playlist": {1}})
        self.assertEqual(library["tracks"][0]["Album"], "Album")
        self.assertEqual(self.device.ios_space, (8000, 4000))
        result = backend.export_tracks(self.device, library["tracks"], self.root)
        self.assertEqual(result[0].name, "Artist - Track.m4a")
        self.assertEqual(result[0].read_bytes(), b"media")
        self.assertEqual(backend.export_tracks(self.device, library["tracks"], self.root), [])
        result[0].write_bytes(b"edited")
        new_copy = backend.export_tracks(self.device, library["tracks"], self.root)
        self.assertEqual(new_copy[0].name, "Artist - Track (2).m4a")
        self.assertEqual(result[0].read_bytes(), b"edited")
        self.assertEqual(backend.export_tracks(self.device, library["tracks"], self.root), [])

    def test_ios6_sync_status(self):
        stream = io.BytesIO()
        for command, params in [
                ("Capabilities", {"GrappaSupportInfo": {"protocolVersion": 1}}),
                ("InstalledAssets", {}),
                ("AssetMetrics", {"Media": {"Music": {"_Count": 1}}}),
                ("SyncAllowed", {"ManualSync": True})]:
            message = plistlib.dumps({"Command": command, "Params": params, "Session": 0},
                                     fmt=plistlib.FMT_BINARY)
            stream.write(struct.pack("<I", len(message)) + message)
        stream.seek(0)
        self.assertEqual(ios_usb._sync_status(stream.read), {"version": 1, "tracks": 1, "manual": True})

    def test_invalid_sync_frame(self):
        with self.assertRaises(OSError):
            ios_usb._sync_status(io.BytesIO(struct.pack("<I", 0xffffffff)).read)

    def test_partial_airtraffic_response_survives_timeout(self):
        chunks = iter([(0, b"ab"), (ios_usb.SERVICE_E_TIMEOUT, b""),
                       (ios_usb.SERVICE_E_TIMEOUT, b"c"), (0, b"d")])

        def receive(_client, buffer, _size, count, _timeout):
            status, data = next(chunks)
            ctypes.memmove(buffer, data, len(data))
            count._obj.value = len(data)
            return status

        class Lib:
            service_receive_with_timeout = staticmethod(receive)

        self.assertEqual(ios_usb._receive(Lib(), None, 4), b"abcd")

    def test_airtraffic_connection_closed_is_retryable(self):
        class Lib:
            @staticmethod
            def service_receive_with_timeout(*_args):
                return -3

        with self.assertRaises(ios_usb.AirTrafficTransportError):
            ios_usb._receive(Lib(), None, 4)

    @patch.object(ios_usb.sys, "platform", "win32")
    def test_scans_both_transports_and_prefers_wsl(self):
        external = DeviceInfo(ios_udid="test", ios_mux_port=ios_usb.WSL_PORT)
        apple = DeviceInfo(ios_udid="test", ios_mux_port=ios_usb.APPLE_PORT)
        other = DeviceInfo(ios_udid="other", ios_mux_port=ios_usb.APPLE_PORT)
        with patch.object(ios_usb, "_scan_port", side_effect=[[external], [apple, other]]):
            self.assertEqual(ios_usb.scan(), [external, other])
        with patch.object(ios_usb, "_scan_port", side_effect=[OSError(), [apple]]):
            self.assertEqual(ios_usb.scan(), [apple])

    def test_ios_connection_error_does_not_hide_nano_devices(self):
        nano = DeviceInfo(model_family="iPod Nano", generation="6th Gen")
        with patch.object(backend, "scan_for_ipods", return_value=[nano]), \
                patch.object(ios_usb, "scan", side_effect=OSError("USB unavailable")):
            self.assertEqual(backend.scan_devices(), [nano])

    def test_interrupted_transfer(self):
        def disconnect(path, out):
            out.write(b"partial")
            raise OSError("USB disconnected")

        self.afc.download.side_effect = disconnect
        with self.assertRaises(OSError):
            backend.export_tracks(self.device, [{"raw_path": "/Files/test.txt"}], self.root)
        self.assertFalse((self.root / "test.txt").exists())
        local = self.root / "test.txt"
        local.write_bytes(b"whole")
        self.afc.upload.side_effect = OSError("USB disconnected")
        with self.assertRaises(OSError):
            backend.add_files(self.device, [local], "Файлы", None)
        self.afc.remove.assert_called_once_with(self.afc.upload.call_args.args[0])
        self.afc.rename.assert_not_called()

    def test_empty_ios6_library_does_not_open_stale_cdb(self):
        database = self.root / "library.db"
        with closing(sqlite3.connect(database)) as db:
            db.executescript("""
                CREATE TABLE item(item_pid INTEGER, base_location_id INTEGER);
                CREATE TABLE item_extra(item_pid INTEGER, location TEXT);
                CREATE TABLE base_location(base_location_id INTEGER, path TEXT);
                CREATE TABLE db_info(primary_container_pid INTEGER);
                CREATE TABLE container(container_pid INTEGER, name TEXT, is_hidden INTEGER);
                CREATE TABLE container_items(container_pid INTEGER, item_pid_data BLOB);
                INSERT INTO db_info VALUES(1);
                INSERT INTO container VALUES(1, 'Library', 0), (2, 'Hidden', 1), (3, 'Playlist', 0);
            """)
        self.afc.download.side_effect = lambda path, out: out.write(database.read_bytes())
        library = backend.load_library(self.device)
        self.assertEqual(library["tracks"], [])
        self.assertEqual(library["playlists"], {"Playlist": set()})
        self.afc.download.assert_called_once()
        self.assertTrue(self.afc.download.call_args.args[0].endswith("MediaLibrary.sqlitedb"))

    def test_prevent_writing_unsupported_media_and_escaping_files(self):
        source = self.root / "track.mp3"
        source.write_bytes(b"data")
        with self.assertRaises(RuntimeError):
            backend.add_files(self.device, [source], "Видео", None)
        with self.assertRaises(ValueError):
            backend.delete_items(self.device, raw_paths=["/Files/../iTunes_Control/Music/track.mp3"])
        with patch.object(backend.ios_import, "delete_music", side_effect=ValueError("Stale selection")):
            with self.assertRaises(ValueError):
                backend.delete_items(self.device, [1])
        self.afc.remove.assert_not_called()
        self.afc.upload.assert_not_called()

    def test_music_upload_uses_native_sync(self):
        source = self.root / "track.mp3"
        source.write_bytes(b"data")
        with patch.object(backend.ios_import, "add_music", return_value=1) as sync:
            self.assertEqual(backend.add_files(self.device, [source], "Музыка", None), 1)
            self.assertEqual(sync.call_args.args[0], self.device)
            self.assertEqual(sync.call_args.args[1], [source.resolve()])
        self.afc.upload.assert_not_called()

    def test_delete_uses_native_sync_and_clear_includes_files(self):
        with patch.object(ios_import, "delete_music", return_value=2) as sync, \
                patch.object(ios_media, "delete_files") as delete_files:
            self.assertEqual(backend.delete_items(self.device, [1, 2]), 2)
            self.assertEqual(sync.call_args.args[1], {1, 2})
            delete_files.assert_not_called()
            with patch.object(ios_media, "library", return_value={"files": ["/Files/a.txt"]}):
                self.assertEqual(backend.delete_items(self.device, clear=True), 3)
            self.assertTrue(sync.call_args.kwargs["clear"])
            self.assertEqual(delete_files.call_args.args[1], ["/Files/a.txt"])

    def test_clear_preserves_system_playlists(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE container(container_pid INTEGER, is_hidden INTEGER,
                                       distinguished_kind INTEGER, smart_is_genius INTEGER,
                                       is_ignored_syncing INTEGER);
                INSERT INTO container VALUES (1,0,0,0,0),(2,1,0,0,0),(3,0,0,1,1),
                                             (4,0,1,0,0),(5,0,0,0,0);
            """)
            self.assertEqual(ios_import._ordinary_playlists(db, 1), {5})

    def test_ready_ios_tracks_sync_during_parallel_conversion(self):
        sources = [self.root / name for name in ("slow.flac", "fast.flac")]
        for source in sources:
            source.write_bytes(source.name.encode())
        fast_committed = threading.Event()
        committed = []

        def prepare(source, cache, index, reduce_to):
            if source == sources[0]:
                self.assertTrue(fast_committed.wait(timeout=5))
            encoded = cache / f"{index}.m4a"
            encoded.write_bytes(source.name.encode())
            return ios_import.Asset(encoded, source.name, encoded.stat().st_size,
                                    source.name.encode(), {"pid": index + 10})

        def commit(device, assets, cache, progress, verify, completed):
            for asset in assets:
                self.assertTrue(asset.file.is_file())
                committed.append(asset.name)
                if asset.name == "fast.flac":
                    fast_committed.set()
            return len(assets)

        with patch.object(ios_import.os, "cpu_count", return_value=4), \
                patch.object(ios_import, "_prepare", side_effect=prepare), \
                patch.object(ios_import, "_commit_assets", side_effect=commit):
            self.assertEqual(ios_import.add_music(self.device, sources, 128, lambda _s: None), 2)
        self.assertEqual(committed, ["fast.flac", "slow.flac"])

    def test_metadata_signature_matches_public_synthetic_vector(self):
        # Rustunes MIT test vector, synthetic reply and operation (see Rustunes-LICENSE.txt).
        reply = bytes.fromhex("010101b2d925e367650bd13c1f7a9dc3b19c402d54656bdba01a4e9280b2d1964"
                              "2a34a0664c516d7f638f037b40a0d5b2e18b68a556e619be9e1b384234a02df"
                              "4076bffa4c46300ff8478a1160ec4169e3cc48")
        self.assertEqual(len(ios_import.HOST_REQUEST), 84)
        self.assertEqual(ios_import._sign_metadata(reply, b"\x13"),
                         bytes.fromhex("01907d3304fd17e06380cd1d8e06fbc0d6876042c4"))
        with self.assertRaises(RuntimeError):
            ios_import._sign_metadata(reply[:-1], b"\x13")

    def test_manifest_accepts_only_new_audio_and_known_ancillary_assets(self):
        asset = ios_import.Asset(self.root / "track.mp3", "Track", 5, b"", {"pid": 42})
        requests = [{"AssetID": "1", "Variant": {"AssetParts": 4}, "IsDownload": True},
                    {"AssetID": "42", "Variant": {"AssetParts": 5}, "IsDownload": True},
                    {"AssetID": "20", "Variant": {"AssetParts": 6}, "IsDownload": True}]
        manifest = {"Params": {"AssetManifest": {"Media": requests}}}
        self.assertEqual(ios_import._asset_requests(manifest, [asset], {"20"}),
                         ({"42": asset}, ["1", "20"]))
        requests[2]["Variant"]["AssetParts"] = 1
        with self.assertRaises(OSError):
            ios_import._asset_requests(manifest, [asset], {"20"})

    def test_recovery_keeps_verified_tracks_and_removes_only_incomplete_batch(self):
        journal = self.root / "pending.plist"
        good = "/iTunes_Control/Music/F00/GOOD.mp3"
        partial = "/iTunes_Control/Music/F01/PART.mp3"
        old = "/iTunes_Control/Music/F02/OLD.mp3"
        ios_import._save_pending(journal, {"library_id": "library", "db_pid": 5, "assets": [
            {"pid": 1, "size": 4, "digest": b"good", "path": good},
            {"pid": 2, "size": 5, "digest": b"bad", "path": partial},
        ]})
        tracks = [{"dbid": 1, "Location": good}, {"dbid": 3, "Location": old}]
        before = ios_import.LibraryState("library", "0", {}, 5, tracks, {1, 2, 3}, set())
        after = ios_import.LibraryState("library", "1", {}, 5, tracks, {1, 3}, set())
        with patch.object(ios_usb, "connect") as connect, \
                patch.object(ios_import, "_state", side_effect=[before, after]), \
                patch.object(ios_import, "_remote_digest", return_value=b"good"), \
                patch.object(ios_import, "_delete_music") as delete:
            afc = connect.return_value.__enter__.return_value
            afc.stat.return_value = {"st_size": "4", "st_ifmt": "S_IFREG"}
            self.assertEqual(ios_import._recover_pending(self.device, journal, self.root, lambda _: None), {1})
            self.assertEqual(delete.call_args.args[1], {2})
            afc.remove.assert_called_once_with(partial)
        self.assertFalse(journal.exists())

    def test_retry_reconciles_partial_batch_and_only_retries_missing_asset(self):
        journal = self.root / "pending.plist"
        assets = [ios_import.Asset(self.root / f"{pid}.mp3", str(pid), 5, b"same", {"pid": pid})
                  for pid in (1, 2)]

        def commit(device, batch, cache, progress, verify, pending, completed):
            if len(batch) == 2:
                pending.write_bytes(b"pending")
                raise ios_usb.AirTrafficTransportError("incomplete response")
            self.assertEqual([a.pid for a in batch], [2])
            return {2}

        def recover(*_args):
            journal.unlink()
            return {1}

        with patch.object(ios_import, "_commit_once", side_effect=commit) as sync, \
                patch.object(ios_import, "_recover_pending", side_effect=recover), \
                patch.object(ios_import.time, "sleep"):
            self.assertEqual(ios_import._commit_assets(self.device, assets, self.root, lambda _: None, True), 2)
            self.assertEqual(sync.call_count, 2)

    def test_resume_skips_conversion_for_confirmed_source(self):
        source = self.root / "track.mp3"
        source.write_bytes(b"song")
        key = ios_import._source_key(source, 192)
        with patch.object(ios_import, "_validated_sources", return_value={key}), \
                patch.object(ios_import, "_prepare") as prepare, \
                patch.object(ios_import, "_commit_assets") as commit:
            self.assertEqual(ios_import.add_music(self.device, [source], 192, lambda _: None), 0)
            prepare.assert_not_called()
            commit.assert_not_called()

    def test_existing_audio_matches_digest_even_if_ios_changed_tags(self):
        asset = ios_import.Asset(self.root / "track.mp3", "Track", 5, b"digest", {"pid": 1})
        track = {"dbid": 2, "Title": "Other title", "Artist": "Other artist", "FileSize": 5,
                 "Location": "/iTunes_Control/Music/F00/SONG.mp3"}
        self.afc.stat.side_effect = None
        self.afc.stat.return_value = {"st_size": "5"}
        with patch.object(ios_import, "_remote_digest", return_value=b"digest"):
            self.assertEqual(ios_import._matching_track(self.afc, asset, [track]), track)
