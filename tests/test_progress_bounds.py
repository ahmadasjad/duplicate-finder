"""Tests for progress clamping and monotonic multi-stage progress reporting."""

import asyncio
import contextlib
import importlib
import os
import tempfile
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

config_mod = importlib.import_module("app.config")
base_mod = importlib.import_module("app.storage_providers.base")
local_mod = importlib.import_module("app.storage_providers.local_filesystem")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")
ui_mod = importlib.import_module("app.ui")


class _SessionState(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name, value):
        self[name] = value


class TestProgressBoundsAndMonotonicity(unittest.TestCase):
    """Verify progress bounds clamping and non-decreasing scan progress."""

    def test_get_float_env_clamps_bounds_and_rejects_non_finite(self):
        with patch.dict(os.environ, {"TEST_PORTION": "-0.5"}):
            self.assertEqual(config_mod._get_float_env("TEST_PORTION", 0.2, 0.0, 1.0), 0.0)
        with patch.dict(os.environ, {"TEST_PORTION": "1.75"}):
            self.assertEqual(config_mod._get_float_env("TEST_PORTION", 0.2, 0.0, 1.0), 1.0)
        with patch.dict(os.environ, {"TEST_PORTION": "nan"}):
            self.assertEqual(config_mod._get_float_env("TEST_PORTION", 0.2, 0.0, 1.0), 0.2)
        with patch.dict(os.environ, {"TEST_PORTION": "inf"}):
            self.assertEqual(config_mod._get_float_env("TEST_PORTION", 0.2, 0.0, 1.0), 0.2)
        with patch.dict(os.environ, {"TEST_PORTION": "not-a-float"}):
            self.assertEqual(config_mod._get_float_env("TEST_PORTION", 0.2, 0.0, 1.0), 0.2)
        with patch.dict(os.environ, {"TEST_PORTION": "0.6"}):
            self.assertEqual(config_mod._get_float_env("TEST_PORTION", 0.2, 0.0, 1.0), 0.6)

    def test_prefetch_progress_clamps_when_portion_at_or_above_one(self):
        for portion in (1.0, 1.5, -0.3):
            provider = gd_mod.GoogleDriveProvider.__new__(gd_mod.GoogleDriveProvider)
            provider._SCAN_MEDIA_PREFETCH_PROGRESS_PORTION = portion
            provider._run_coroutine = asyncio.run

            async def _fake_prefetch(ids, is_thumbnail=False, progress_callback=None, **_kwargs):
                if progress_callback:
                    progress_callback(0.5, "half")
                    progress_callback(1.0, "done")
                return {} if _kwargs.get("cache_only") else {fid: b"bytes" for fid in ids}

            provider.google_service = unittest.mock.MagicMock()
            provider.google_service.drive_cache.has_cached_media.return_value = False
            provider.google_service.drive_cache.get_cached_media.return_value = None
            provider.google_service.prefetch_media = _fake_prefetch

            emitted = []
            files = [
                gd_mod.GoogleDriveFile(drive=None, id="f1", name="a.jpg", size=10, mimeType="image/jpeg"),
                gd_mod.GoogleDriveFile(drive=None, id="f2", name="b.jpg", size=10, mimeType="image/jpeg"),
            ]
            provider._prefetch_media_for_scan(files, update_progress=lambda p, s="": emitted.append(p))

            self.assertTrue(emitted)
            for value in emitted:
                self.assertGreaterEqual(value, 0.0)
                self.assertLessEqual(value, 1.0)
            self.assertEqual(emitted, sorted(emitted))

    def test_gdrive_scan_directory_progress_is_monotonic_and_bounded(self):
        provider = gd_mod.GoogleDriveProvider.__new__(gd_mod.GoogleDriveProvider)
        provider._SCAN_MEDIA_PREFETCH_PROGRESS_PORTION = 0.2
        provider._run_coroutine = asyncio.run
        provider.google_service = unittest.mock.MagicMock()
        provider.google_service.is_user_authenticated.return_value = True
        provider.google_service.drive_cache.has_cached_media.return_value = True
        provider.google_service.drive_cache.get_cached_media.return_value = b"img"

        files = [
            gd_mod.GoogleDriveFile(drive=None, id="1", name="a.txt", size=1024, md5Checksum="h1", mimeType="text/plain"),
            gd_mod.GoogleDriveFile(drive=None, id="2", name="b.txt", size=1024, md5Checksum="h2", mimeType="text/plain"),
        ]

        async def _fake_collect(_folder, _rec, update_progress=None):
            if update_progress:
                update_progress(0.05, "Collecting...")
            return files

        def _fake_similar(all_files, _filters, _exact, update_progress=None):
            if update_progress:
                update_progress(0.0, "sim start")
                update_progress(0.5, "sim mid")
                update_progress(1.0, "sim done")
            return {"sim_1": list(all_files)}

        provider._collect_files = _fake_collect
        provider.find_duplicates_similar = _fake_similar

        emitted = []
        filters = base_mod.ScanFilterOptions(enable_similarity_detection=True, similarity_threshold=0.8)
        provider.scan_directory({"folder_id": "root"}, filters, update_progress=lambda p, s="": emitted.append(p))

        self.assertTrue(emitted)
        for value in emitted:
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 1.0)
        self.assertEqual(emitted, sorted(emitted))
        self.assertEqual(emitted[0], 0.0)
        self.assertEqual(emitted[-1], 1.0)

    def test_local_scan_directory_progress_is_monotonic_and_bounded(self):
        provider = local_mod.LocalFileSystemProvider.__new__(local_mod.LocalFileSystemProvider)

        def _fake_similar(all_files, _filters, _exact, update_progress=None):
            if update_progress:
                update_progress(0.0, "sim start")
                update_progress(1.0, "sim done")
            return {"sim_1": list(all_files)}

        provider.find_duplicates_similar = _fake_similar

        with tempfile.TemporaryDirectory() as tmpdir:
            for idx in range(2):
                with open(os.path.join(tmpdir, f"f{idx}.txt"), "w", encoding="utf-8") as fh:
                    fh.write(f"unique content {idx}")

            emitted = []
            filters = base_mod.ScanFilterOptions(
                exclude_hidden=False,
                exclude_shortcuts=False,
                exclude_system=False,
                enable_similarity_detection=True,
                similarity_threshold=0.8,
            )
            provider.scan_directory({"path": tmpdir}, filters, update_progress=lambda p, s="": emitted.append(p))

        self.assertTrue(emitted)
        for value in emitted:
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 1.0)
        self.assertEqual(emitted, sorted(emitted))

    def test_ui_update_progress_clamps_out_of_range_and_non_finite_values(self):
        seen_progress = []

        class _Bar:
            def progress(self, value):
                seen_progress.append(value)

            def empty(self):
                pass

        class _Status:
            def text(self, _s):
                pass

            def empty(self):
                pass

        class _Provider:
            name = "Local"

            def authenticate(self):
                return True

            def get_directory_input_widget(self):
                return {"path": "/tmp"}

            def get_scan_success_msg(self, *_a):
                return "ok"

            def scan_directory(self, _d, _o, update_progress=None):
                update_progress(-0.4, "neg")
                update_progress(1.7, "over")
                update_progress(float("nan"), "nan")
                update_progress(0.5, "mid")
                return {}

        fake_st = unittest.mock.MagicMock()
        fake_st.session_state = _SessionState()
        fake_st.button.return_value = True
        fake_st.progress.return_value = _Bar()
        fake_st.empty.return_value = _Status()
        fake_st.spinner.return_value = contextlib.nullcontext()

        ui = ui_mod.DuplicateFinderUI.__new__(ui_mod.DuplicateFinderUI)
        ui.render_sidebar = lambda _p, _i: "Local Filesystem"
        ui.render_scan_options = lambda: base_mod.ScanFilterOptions(enable_similarity_detection=False)

        with (
            patch.object(ui_mod, "st", fake_st),
            patch.object(ui_mod, "get_storage_providers", return_value={"Local Filesystem": _Provider()}),
            patch.object(ui_mod, "get_provider_info", return_value={}),
        ):
            ui.run()

        self.assertEqual(seen_progress, [0.0, 1.0, 0.0, 0.5])


if __name__ == "__main__":
    unittest.main()
