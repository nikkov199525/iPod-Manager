"""Library deletion rules without requiring a physical iPod."""

from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import ipod_backend as backend


ROOT = Path(__file__).resolve().parents[1]


class FakeExecutor:
    def __init__(self, *_args, **_kwargs):
        pass

    def _track_dict_to_info(self, track):
        return SimpleNamespace(dbid=track["dbid"])

    def _build_and_evaluate_playlists(self, old, remaining, regular, smart):
        return "My iPod", ["user playlist"], ["system smart playlist"]

    def _delete_playcounts_file(self):
        pass


class DeleteTests(TestCase):
    def setUp(self):
        self.device = SimpleNamespace(path=str(ROOT), model_family="iPod Nano", generation="7th Gen")
        self.db = {"mhlt": [
            {"dbid": 1, "Location": ":iPod_Control:Music:F00:A.mp3"},
            {"dbid": 2, "Location": ":iPod_Control:Music:F00:B.mp3"},
        ], "mhlp": [{"Title": "My iPod", "isMaster": True}], "mhlp_smart": []}

    def test_selected_track_keeps_other_tracks_and_playlists(self):
        with patch.object(backend, "_root", return_value=ROOT), \
             patch.object(backend, "_database", return_value=self.db), \
             patch.object(backend, "SyncExecutor", FakeExecutor), \
             patch.object(backend, "_write_database_transaction") as write:
            deleted = backend.delete_items(self.device, [1])

        self.assertEqual(deleted, 1)
        args = write.call_args.args
        self.assertEqual([track.dbid for track in args[2]], [2])
        self.assertEqual(args[3], ["user playlist"])

    def test_clear_removes_all_tracks_and_user_playlists(self):
        with patch.object(backend, "_root", return_value=ROOT), \
             patch.object(backend, "_database", return_value=self.db), \
             patch.object(backend, "SyncExecutor", FakeExecutor), \
             patch.object(backend, "_write_database_transaction") as write:
            deleted = backend.delete_items(self.device, clear=True)

        self.assertEqual(deleted, 2)
        args = write.call_args.args
        self.assertEqual(args[2], [])
        self.assertEqual(args[3], [])
        self.assertEqual(args[4], ["system smart playlist"])

    def test_stale_selection_does_not_write_database(self):
        with patch.object(backend, "_root", return_value=ROOT), \
             patch.object(backend, "_database", return_value=self.db), \
             patch.object(backend, "SyncExecutor", FakeExecutor), \
             patch.object(backend, "_write_database_transaction") as write:
            with self.assertRaises(ValueError):
                backend.delete_items(self.device, [99])
        write.assert_not_called()

    def test_failed_database_write_does_not_delete_track_file(self):
        with patch.object(backend, "_root", return_value=ROOT), \
             patch.object(backend, "_database", return_value=self.db), \
             patch.object(backend, "SyncExecutor", FakeExecutor), \
             patch.object(backend, "_write_database_transaction", side_effect=RuntimeError("write failed")), \
             patch.object(Path, "unlink") as unlink:
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                backend.delete_items(self.device, [1])
        unlink.assert_not_called()

    def test_clear_without_local_data_directory(self):
        # Use the real SyncExecutor: its directed mode must not create data/cache.
        from SyncEngine.sync_executor import SyncExecutor

        with patch.object(backend, "_root", return_value=ROOT), \
             patch.object(backend, "_database", return_value=self.db), \
             patch.object(backend, "_write_database_transaction") as write, \
             patch("SyncEngine.transcode_cache.TranscodeCache.__init__",
                   side_effect=AssertionError("cache should not be created")):
            deleted = backend.delete_items(self.device, clear=True)

        self.assertEqual(deleted, 2)
        self.assertIsInstance(write.call_args.args[1], SyncExecutor)
        self.assertEqual(write.call_args.args[2], [])

    def test_database_transaction_uses_system_temp(self):
        from SyncEngine.sync_executor import SyncExecutor

        executor = SyncExecutor(ROOT, cache_enabled=False)
        with patch.object(executor, "_write_database", return_value=True) as write, \
             patch.object(executor, "_delete_playcounts_file"):
            backend._write_database_transaction(ROOT, executor, [], [], [], "iPod")
        write.assert_called_once()
