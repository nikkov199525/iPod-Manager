"""Cover art is passed to the iPod writer and rolled back on failure."""

import sqlite3
import tempfile
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import ipod_audio
import ipod_backend as backend


def aac_plan(bitrate):
    return lambda _path, _target: ipod_audio.Plan("aac", bitrate)


def prepared(source, plan, cache, name, data=b"AAC", sound_check=1000):
    """Stand-in for ipod_audio.prepare that writes a cached AAC file."""
    if plan.action == "copy":
        target = source
    else:
        target = cache / f"{name}.m4a"
        target.write_bytes(data)
    return ipod_audio.Prepared(file=target, plan=plan, sound_check=sound_check,
                               gapless=dict(ipod_audio.NO_GAPLESS), filetype_desc="AAC audio file")


class AddExecutor:
    def __init__(self, root, **_kwargs):
        self.root = root

    def _copy_to_ipod(self, _source, _transcode, **_kwargs):
        target = self.root / "iPod_Control" / "Music" / "F00" / "A.mp3"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"audio")
        return True, target, False

    def _pc_track_to_info(self, _meta, _location, _transcoded, _destination):
        return SimpleNamespace(dbid=42, mhii_link=0)

    def _build_and_evaluate_playlists(self, *_args):
        return "iPod", [], []


class ArtworkTests(TestCase):
    def test_post_write_verification_checks_both_databases_and_media_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "ipod"
            music = root / "iPod_Control" / "Music" / "F00"
            sqlite_root = root / "iPod_Control" / "iTunes" / "iTunes Library.itlp"
            music.mkdir(parents=True)
            sqlite_root.mkdir(parents=True)
            source = Path(temp) / "cached.m4a"
            destination = music / "track.m4a"
            source.write_bytes(b"same AAC data")
            destination.write_bytes(source.read_bytes())
            dbid = (1 << 63) + 2
            signed_id = dbid - (1 << 64)
            with closing(sqlite3.connect(sqlite_root / "Library.itdb")) as connection:
                connection.execute("CREATE TABLE item (pid INTEGER)")
                connection.execute("INSERT INTO item VALUES (?)", (signed_id,))
                connection.commit()
            with closing(sqlite3.connect(sqlite_root / "Locations.itdb")) as connection:
                connection.execute("CREATE TABLE location (item_pid INTEGER, location TEXT, file_size INTEGER)")
                connection.execute("INSERT INTO location VALUES (?, ?, ?)",
                                   (signed_id, "F00/track.m4a", destination.stat().st_size))
                connection.commit()
            device = SimpleNamespace(path=str(root), model_family="iPod Nano", generation="7th Gen")
            location = ":iPod_Control:Music:F00:track.m4a"
            library = {"tracks": [{"dbid": dbid, "Location": location}]}
            record = [(dbid, location, source, destination)]

            backend._verify_uploaded_files(device, library, record, lambda _message: None)
            destination.write_bytes(b"corrupted AAC")
            with self.assertRaisesRegex(backend.UploadVerificationError, "ошибкой"):
                backend._verify_uploaded_files(device, library, record, lambda _message: None)

    def test_cache_cleanup_retries_a_temporary_windows_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp) / ".ipodmanager-cache-example"
            cache.mkdir()
            (cache / "track.m4a").write_bytes(b"AAC")
            real_rmtree = backend.shutil.rmtree
            attempts = []

            def temporarily_locked(path, **kwargs):
                attempts.append(path)
                if len(attempts) == 1:
                    raise PermissionError(5, "Access is denied", str(path))
                real_rmtree(path, **kwargs)

            with patch.object(backend.shutil, "rmtree", side_effect=temporarily_locked), \
                 patch.object(backend.time, "sleep"):
                backend._remove_aac_cache(cache)

            self.assertEqual(len(attempts), 2)
            self.assertFalse(cache.exists())

    def test_add_passes_original_source_to_artwork_writer(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "ipod"
            root.joinpath("iPod_Control").mkdir(parents=True)
            source = Path(temp) / "music" / "song.mp3"
            source.parent.mkdir()
            source.write_bytes(b"source")
            device = SimpleNamespace(path=str(root), model_family="iPod Nano", generation="7th Gen")
            meta = SimpleNamespace(bitrate=128, art_hash="cover-hash")

            with patch.object(backend, "_root", return_value=root), \
                 patch.object(backend, "_database", return_value={"mhlt": [], "mhlp": [], "mhlp_smart": []}), \
                 patch.object(backend, "_read_source", return_value=meta), \
                 patch.object(backend, "SyncExecutor", AddExecutor), \
                 patch.object(ipod_audio, "plan_for", return_value=ipod_audio.Plan("copy")), \
                 patch.object(ipod_audio, "prepare", side_effect=prepared), \
                 patch.object(backend, "_verify_uploaded_files"), \
                 patch.object(backend, "_write_database_transaction") as write:
                count = backend.add_files(device, [source], "Музыка", None)

            self.assertEqual(count, 1)
            self.assertEqual(write.call_args.kwargs["pc_file_paths"], {42: str(source)})
            self.assertEqual(write.call_args.kwargs["require_art_ids"], {42})

    def test_ready_files_are_copied_while_others_are_still_converting(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "ipod"
            root.joinpath("iPod_Control").mkdir(parents=True)
            app_dir = base / "app"
            app_dir.mkdir()
            sources = [base / "music" / f"song-{number}.mp3" for number in (1, 2)]
            sources[0].parent.mkdir()
            for source in sources:
                source.write_bytes(b"original")
            device = SimpleNamespace(path=str(root), model_family="iPod Nano", generation="7th Gen")
            events = []
            second_copied = threading.Event()

            def prepare(source, plan, cache, name):
                # The first song finishes converting only after the second is on the iPod.
                if source == sources[0]:
                    self.assertTrue(second_copied.wait(timeout=5))
                events.append(("prepare", source.name, plan.bitrate))
                return prepared(source, plan, cache, name, b"AAC with tags and cover")

            class Executor(AddExecutor):
                def __init__(self, root, **kwargs):
                    super().__init__(root, **kwargs)
                    self.next_id = 40

                def _copy_to_ipod(self, source, transcode, **kwargs):
                    events.append(("copy", source.name, transcode))
                    target = self.root / "iPod_Control" / "Music" / "F00" / source.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(source.read_bytes())
                    second_copied.set()
                    return True, target, False

                def _pc_track_to_info(self, *_args):
                    self.next_id += 1
                    return SimpleNamespace(dbid=self.next_id, mhii_link=0, bitrate=0)

            def check_write(_root, _executor, tracks, *_args, **kwargs):
                events.append(("write", len(tracks)))
                # Copied second-first, but the database keeps the chosen order.
                self.assertEqual([track.dbid for track in tracks], [42, 41])
                self.assertEqual([track.bitrate for track in tracks], [128, 128])
                self.assertEqual([track.sound_check for track in tracks], [1000, 1000])
                cached = [Path(path) for path in kwargs["pc_file_paths"].values()]
                self.assertTrue(all(path.is_file() and path.parent.parent == app_dir for path in cached))

            real_remove = backend._remove_aac_cache

            def remove(cache):
                events.append(("cleanup", cache))
                real_remove(cache)

            with patch.object(backend, "_root", return_value=root), \
                 patch.object(backend, "_program_dir", return_value=app_dir), \
                 patch.object(backend, "_database", return_value={"mhlt": [], "mhlp": [], "mhlp_smart": []}), \
                 patch.object(backend, "_read_source", side_effect=lambda _p: SimpleNamespace(bitrate=64, art_hash="cover")), \
                 patch.object(ipod_audio, "plan_for", side_effect=aac_plan(128)), \
                 patch.object(ipod_audio, "prepare", side_effect=prepare), \
                 patch.object(backend, "SyncExecutor", Executor), \
                 patch.object(backend, "_verify_uploaded_files",
                              side_effect=lambda *_args, **_kwargs: events.append(("verify",))), \
                 patch.object(backend, "_remove_aac_cache", side_effect=remove), \
                 patch.object(backend, "_write_database_transaction", side_effect=check_write):
                self.assertEqual(backend.add_files(
                    device, sources, "Музыка", 128,
                    on_library_committed=lambda _library: events.append(("refresh",))), 2)

            self.assertEqual([event[:2] for event in events[:4]],
                             [("prepare", "song-2.mp3"), ("copy", "000002.m4a"),
                              ("prepare", "song-1.mp3"), ("copy", "000001.m4a")])
            self.assertEqual([event[0] for event in events[4:]],
                             ["write", "refresh", "verify", "cleanup"])
            self.assertEqual([events[0][2], events[2][2]], [128, 128])
            self.assertEqual(list(app_dir.iterdir()), [])
            self.assertTrue(all(source.read_bytes() == b"original" for source in sources))

    def test_failed_preparation_removes_already_copied_files(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "ipod"
            root.joinpath("iPod_Control").mkdir(parents=True)
            app_dir = base / "app"
            app_dir.mkdir()
            sources = [base / f"song-{number}.mp3" for number in (1, 2)]
            for source in sources:
                source.write_bytes(b"original")
            device = SimpleNamespace(path=str(root), model_family="iPod Nano", generation="7th Gen")
            first_copied = threading.Event()

            def prepare(source, plan, cache, name):
                if source == sources[1]:
                    self.assertTrue(first_copied.wait(timeout=5))
                    raise RuntimeError("AAC failed")
                return prepared(source, plan, cache, name, b"first AAC")

            class Executor(AddExecutor):
                def _copy_to_ipod(self, *args, **kwargs):
                    result = super()._copy_to_ipod(*args, **kwargs)
                    first_copied.set()
                    return result

            with patch.object(backend, "_root", return_value=root), \
                 patch.object(backend, "_program_dir", return_value=app_dir), \
                 patch.object(backend, "_database", return_value={"mhlt": [], "mhlp": [], "mhlp_smart": []}), \
                 patch.object(backend, "_read_source", return_value=SimpleNamespace(art_hash=None)), \
                 patch.object(ipod_audio, "plan_for", side_effect=aac_plan(192)), \
                 patch.object(ipod_audio, "prepare", side_effect=prepare), \
                 patch.object(backend, "SyncExecutor", Executor), \
                 patch.object(backend, "_write_database_transaction") as write:
                with self.assertRaisesRegex(RuntimeError, "AAC failed"):
                    backend.add_files(device, sources, "Музыка", 192)
            self.assertTrue(first_copied.is_set())
            write.assert_not_called()
            self.assertEqual(list((root / "iPod_Control" / "Music").rglob("*.*")), [])
            self.assertEqual(list(app_dir.iterdir()), [])

    def _add_with_failure(self, choice, fail_in):
        """Add three songs; the second fails in fail_in ("prepare" or "copy")."""
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "ipod"
            root.joinpath("iPod_Control").mkdir(parents=True)
            app_dir = base / "app"
            app_dir.mkdir()
            sources = [base / f"song-{number}.mp3" for number in (1, 2, 3)]
            for source in sources:
                source.write_bytes(source.name.encode())
            device = SimpleNamespace(path=str(root), model_family="iPod Nano", generation="7th Gen")
            asked = []

            def prepare(source, plan, cache, name):
                if fail_in == "prepare" and source == sources[1]:
                    raise RuntimeError("AAC failed")
                return prepared(source, plan, cache, name, source.name.encode())

            class Executor(AddExecutor):
                next_id = 40

                def _copy_to_ipod(self, source, _transcode, **_kwargs):
                    target = self.root / "iPod_Control" / "Music" / "F00" / source.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(source.read_bytes())
                    return True, target, False

                def _pc_track_to_info(self, _meta, _location, _transcoded, destination):
                    if fail_in == "copy" and destination.read_bytes() == b"song-2.mp3":
                        raise RuntimeError("bad tags")
                    Executor.next_id += 1
                    return SimpleNamespace(dbid=Executor.next_id, mhii_link=0, bitrate=0,
                                           name=destination.read_bytes().decode())

            def on_error(path, error):
                asked.append((path.name, str(error)))
                return choice

            with patch.object(backend, "_root", return_value=root), \
                 patch.object(backend, "_program_dir", return_value=app_dir), \
                 patch.object(backend.os, "cpu_count", return_value=1), \
                 patch.object(backend, "_database", return_value={"mhlt": [], "mhlp": [], "mhlp_smart": []}), \
                 patch.object(backend, "_read_source", return_value=SimpleNamespace(art_hash=None)), \
                 patch.object(ipod_audio, "plan_for", side_effect=aac_plan(128)), \
                 patch.object(ipod_audio, "prepare", side_effect=prepare), \
                 patch.object(backend, "SyncExecutor", Executor), \
                 patch.object(backend, "load_library", return_value={"tracks": []}), \
                 patch.object(backend, "_verify_uploaded_files"), \
                 patch.object(backend, "_write_database_transaction") as write:
                count = backend.add_files(device, sources, "Музыка", 128, on_track_error=on_error)

            written = [track.name for track in write.call_args.args[2]]
            on_ipod = sorted(path.read_bytes().decode()
                             for path in (root / "iPod_Control" / "Music").rglob("*.m4a"))
            return count, asked, written, on_ipod, list(app_dir.iterdir())

    def test_ignored_error_leaves_out_only_the_failed_track(self):
        for fail_in in ("prepare", "copy"):
            with self.subTest(fail_in=fail_in):
                count, asked, written, on_ipod, cache = self._add_with_failure(
                    backend.ON_ERROR_SKIP, fail_in)
                self.assertEqual(count, 2)
                self.assertEqual([name for name, _error in asked], ["song-2.mp3"])
                self.assertEqual(written, ["song-1.mp3", "song-3.mp3"])
                self.assertEqual(on_ipod, ["song-1.mp3", "song-3.mp3"])
                self.assertEqual(cache, [])

    def test_commit_after_error_writes_tracks_copied_so_far(self):
        count, asked, written, on_ipod, cache = self._add_with_failure(
            backend.ON_ERROR_COMMIT, "prepare")
        self.assertEqual(count, 1)
        self.assertEqual(len(asked), 1)
        self.assertEqual(written, ["song-1.mp3"])
        self.assertEqual(on_ipod, ["song-1.mp3"])
        self.assertEqual(cache, [])

    def test_rollback_after_error_removes_this_upload(self):
        with self.assertRaisesRegex(RuntimeError, "song-2.mp3: AAC failed"):
            self._add_with_failure(backend.ON_ERROR_ROLLBACK, "prepare")

    def test_skipped_check_does_not_compare_file_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            music = root / "iPod_Control" / "Music" / "F00"
            music.mkdir(parents=True)
            destination = music / "A.m4a"
            destination.write_bytes(b"on iPod")
            source = root / "cached.m4a"
            source.write_bytes(b"different")
            device = SimpleNamespace(path=str(root), model_family="iPod Nano", generation="5th Gen")
            library = {"tracks": [{"dbid": 7, "Location": ":iPod_Control:Music:F00:A.m4a"}]}
            records = [(7, ":iPod_Control:Music:F00:A.m4a", source, destination)]

            backend._verify_uploaded_files(device, library, records, lambda _m: None,
                                           compare_bytes=False)
            with self.assertRaises(backend.UploadVerificationError):
                backend._verify_uploaded_files(device, library, records, lambda _m: None)

    def test_cleanup_failure_keeps_the_successful_upload_count(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "ipod"
            root.joinpath("iPod_Control").mkdir(parents=True)
            app_dir = base / "app"
            app_dir.mkdir()
            source = base / "song.mp3"
            source.write_bytes(b"original")
            device = SimpleNamespace(path=str(root), model_family="iPod Nano", generation="7th Gen")

            def refuse_cleanup(cache):
                raise backend.CacheCleanupError(cache, PermissionError(5, "Access denied"))

            with patch.object(backend, "_root", return_value=root), \
                 patch.object(backend, "_program_dir", return_value=app_dir), \
                 patch.object(backend, "_database", return_value={"mhlt": [], "mhlp": [], "mhlp_smart": []}), \
                 patch.object(backend, "_read_source", return_value=SimpleNamespace(art_hash=None)), \
                 patch.object(ipod_audio, "plan_for", side_effect=aac_plan(128)), \
                 patch.object(ipod_audio, "prepare", side_effect=prepared), \
                 patch.object(backend, "_remove_aac_cache", side_effect=refuse_cleanup), \
                 patch.object(backend, "SyncExecutor", AddExecutor), \
                 patch.object(backend, "_verify_uploaded_files"), \
                 patch.object(backend, "_write_database_transaction"):
                with self.assertRaises(backend.CacheCleanupError) as caught:
                    backend.add_files(device, [source], "Музыка", 128)

            self.assertEqual(caught.exception.uploaded, 1)

    def test_failed_post_write_verification_retains_cache_and_ipod_file(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "ipod"
            root.joinpath("iPod_Control").mkdir(parents=True)
            app_dir = base / "app"
            app_dir.mkdir()
            source = base / "song.mp3"
            source.write_bytes(b"original")
            device = SimpleNamespace(path=str(root), model_family="iPod Nano", generation="7th Gen")

            with patch.object(backend, "_root", return_value=root), \
                 patch.object(backend, "_program_dir", return_value=app_dir), \
                 patch.object(backend, "_database", return_value={"mhlt": [], "mhlp": [], "mhlp_smart": []}), \
                 patch.object(backend, "_read_source", return_value=SimpleNamespace(art_hash=None)), \
                 patch.object(ipod_audio, "plan_for", side_effect=aac_plan(128)), \
                 patch.object(ipod_audio, "prepare", side_effect=prepared), \
                 patch.object(backend, "_verify_uploaded_files",
                              side_effect=RuntimeError("bad copy")), \
                 patch.object(backend, "SyncExecutor", AddExecutor), \
                 patch.object(backend, "_write_database_transaction"):
                with self.assertRaisesRegex(backend.UploadVerificationError, "bad copy"):
                    backend.add_files(device, [source], "Музыка", 128)

            self.assertEqual(len(list(app_dir.glob(".ipodmanager-cache-*/*.m4a"))), 1)
            self.assertTrue((root / "iPod_Control" / "Music" / "F00" / "A.mp3").is_file())

    def test_failed_cover_write_restores_database_and_artwork(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            itunes = root / "iPod_Control" / "iTunes"
            artwork = root / "iPod_Control" / "Artwork"
            itunes.mkdir(parents=True)
            artwork.mkdir(parents=True)
            database = itunes / "iTunesCDB"
            cover_db = artwork / "ArtworkDB"
            old_image = artwork / "F1073_1.ithmb"
            new_image = artwork / "F1085_1.ithmb"
            database.write_bytes(b"old database")
            cover_db.write_bytes(b"old covers")
            old_image.write_bytes(b"old image")

            class FailedArtExecutor:
                def _write_database(self, _tracks, **_kwargs):
                    database.write_bytes(b"new database")
                    cover_db.write_bytes(b"new covers")
                    old_image.write_bytes(b"new image")
                    new_image.write_bytes(b"extra image")
                    return True

                def _delete_playcounts_file(self):
                    raise AssertionError("Must not run after rollback")

            track = SimpleNamespace(dbid=42, mhii_link=0)
            with self.assertRaisesRegex(RuntimeError, "обложки"):
                backend._write_database_transaction(
                    root, FailedArtExecutor(), [track], [], [], "iPod",
                    pc_file_paths={42: "source.mp3"}, require_art_ids={42})
            self.assertEqual(database.read_bytes(), b"old database")
            self.assertEqual(cover_db.read_bytes(), b"old covers")
            self.assertEqual(old_image.read_bytes(), b"old image")
            self.assertFalse(new_image.exists())
