"""Tests for GoogleDriveProvider.scan_directory filter enforcement."""

import asyncio
import importlib
import unittest

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

base_mod = importlib.import_module("app.storage_providers.base")
exc_mod = importlib.import_module("app.storage_providers.exceptions")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")


class _FakeGoogleService:
    def is_user_authenticated(self):
        return True


def _make_drive_file(fid, name, size, md5=None):
    return gd_mod.GoogleDriveFile(
        drive=None,
        id=fid,
        name=name,
        size=size,
        md5Checksum=md5,
        mimeType="image/png",
    )


class TestGoogleDriveScanFilters(unittest.TestCase):
    """Ensure scan filters apply before both media prefetch and similarity scanning."""

    def _setup_provider(self, collected):
        provider = gd_mod.GoogleDriveProvider.__new__(gd_mod.GoogleDriveProvider)
        provider.google_service = _FakeGoogleService()
        provider._collect_files = lambda _folder, _rec, update_progress=None: asyncio.sleep(0, result=collected)
        provider._run_coroutine = asyncio.run
        return provider

    def test_filters_exclude_files_before_prefetch_and_similarity(self):
        collected = [
            _make_drive_file("1", ".hidden.png", 10 * 1024, "h1"),
            _make_drive_file("2", "tiny.png", 1 * 1024, "h2"),
            _make_drive_file("3", "huge.png", 500 * 1024, "h3"),
            _make_drive_file("4", "valid_a.png", 20 * 1024, "h4"),
            _make_drive_file("5", "valid_b.png", 30 * 1024, "h5"),
            _make_drive_file("6", "nosize.png", None, "h6"),
        ]
        provider = self._setup_provider(collected)

        prefetched = []
        similar_inputs = []
        progress_msgs = []

        provider._prefetch_media_for_scan = lambda files, update_progress=None: prefetched.extend(f["id"] for f in files)
        provider.find_duplicates_similar = lambda all_files, _f, _ex, update_progress=None: (
            similar_inputs.extend(f["id"] for f in all_files),
            {"sim_1": list(all_files)} if len(all_files) > 1 else {},
        )[1]

        filters = base_mod.ScanFilterOptions(
            exclude_hidden=True,
            min_size_kb=5,
            max_size_kb=100,
            enable_similarity_detection=True,
            similarity_threshold=0.9,
        )
        result = provider.scan_directory(
            {"folder_id": "root"},
            filters,
            update_progress=lambda p, s="": progress_msgs.append((p, s)),
        )

        self.assertEqual(prefetched, ["4", "5"])
        self.assertEqual(similar_inputs, ["4", "5"])
        self.assertEqual([f["id"] for f in result["group_1"]], ["4", "5"])
        self.assertTrue(any("Found 2 files." in msg for _, msg in progress_msgs))

    def test_raises_no_file_found_when_all_files_filtered_out(self):
        collected = [
            _make_drive_file("1", ".hidden.png", 10 * 1024, "h1"),
            _make_drive_file("2", "tiny.png", 1 * 1024, "h2"),
        ]
        provider = self._setup_provider(collected)

        prefetched = []
        similar_inputs = []
        provider._prefetch_media_for_scan = lambda files, update_progress=None: prefetched.extend(files)
        provider.find_duplicates_similar = lambda all_files, *_a, **_kw: similar_inputs.extend(all_files) or {}

        filters = base_mod.ScanFilterOptions(
            exclude_hidden=True,
            min_size_kb=100,
            max_size_kb=200,
            enable_similarity_detection=True,
            similarity_threshold=0.9,
        )
        with self.assertRaises(exc_mod.NoFileFoundException):
            provider.scan_directory({"folder_id": "root"}, filters)

        self.assertEqual(prefetched, [])
        self.assertEqual(similar_inputs, [])


if __name__ == "__main__":
    unittest.main()
