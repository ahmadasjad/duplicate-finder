"""Tests for single-write Drive prefetch caching and bounded memory retention."""

import asyncio
import importlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

cache_mod = importlib.import_module("app.storage_providers.google_drive.cache_manager")
gu_mod = importlib.import_module("app.storage_providers.google_drive.google_utils")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")


class _RecordingCache(cache_mod.DriveCache):
    """DriveCache subclass recording cache_media and get_cached_media call counts."""

    def __init__(self, cache_dir: Path):
        super().__init__(cache_dir=cache_dir)
        self.cache_media_calls = []
        self.get_cached_media_calls = []

    def cache_media(self, file_id, media_type, media_content):
        self.cache_media_calls.append((file_id, media_type, len(media_content)))
        return super().cache_media(file_id, media_type, media_content)

    def get_cached_media(self, file_id: str, max_age_hours: int = 24):
        self.get_cached_media_calls.append(file_id)
        return super().get_cached_media(file_id, max_age_hours=max_age_hours)


class TestGoogleDrivePrefetchCaching(unittest.TestCase):
    """Verify scan prefetch writes once to SQLite and bounds in-memory retention."""

    def _make_provider_with_real_service(self, cache: cache_mod.DriveCache):
        gs = gu_mod.GoogleService.__new__(gu_mod.GoogleService)
        gs.drive_cache = cache
        gs.service = object()

        provider = gd_mod.GoogleDriveProvider.__new__(gd_mod.GoogleDriveProvider)
        provider.google_service = gs
        provider._SCAN_MEDIA_PREFETCH_PROGRESS_PORTION = 0.2
        provider._run_coroutine = asyncio.run
        return gs, provider

    def test_has_cached_media_checks_presence_and_evicts_expired_rows(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=Path(tmpdir))
            self.addCleanup(cache.close)

            self.assertFalse(cache.has_cached_media("f1"))
            cache.cache_media("f1", "image/jpeg", b"hello")
            self.assertTrue(cache.has_cached_media("f1", max_age_hours=24))

            # Force row timestamp to 48 hours ago and confirm expiry cleanup
            stale_ts = int(time.time()) - (48 * 3600)
            with cache._get_connection() as conn:
                conn.execute(
                    "UPDATE media_storage SET timestamp = ? WHERE file_id = ?",
                    (stale_ts, "f1"),
                )
            self.assertFalse(cache.has_cached_media("f1", max_age_hours=24))
            self.assertIsNone(cache.get_cached_media("f1", max_age_hours=24))

    def test_scan_prefetch_writes_once_skips_blob_reads_and_retains_no_memory(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = _RecordingCache(cache_dir=Path(tmpdir))
            self.addCleanup(cache.close)
            cache.cache_media("cached_1", "image/png", b"ALREADY_CACHED")
            cache.cache_media_calls.clear()

            gs, provider = self._make_provider_with_real_service(cache)
            downloads = []

            def _fake_download(file_id: str, is_thumbnail: bool):
                downloads.append((file_id, is_thumbnail))
                return f"PAYLOAD_{file_id}".encode("utf-8")

            gs._download_file_media = _fake_download

            files = [
                {"name": "skip_no_id.png", "mimeType": "image/png"},
                {"id": "cached_1", "name": "cached.png", "mimeType": "image/png"},
                {"id": "new_1", "name": "new1.jpg", "mimeType": "image/jpeg"},
                {"id": "new_2", "name": "new2.pdf", "mimeType": "application/pdf"},
            ]

            provider._prefetch_media_for_scan(files)

            # Cached item must not be re-downloaded or read into RAM during scan prefetch
            self.assertEqual(downloads, [("new_1", False), ("new_2", False)])
            self.assertEqual(cache.get_cached_media_calls, [])

            # Each newly downloaded item is written once with its MIME type
            self.assertEqual(
                cache.cache_media_calls,
                [
                    ("new_1", "image/jpeg", len(b"PAYLOAD_new_1")),
                    ("new_2", "application/pdf", len(b"PAYLOAD_new_2")),
                ],
            )

            # Scanned dicts must not retain _prefetched_media buffers in memory
            for file_obj in files:
                self.assertNotIn("_prefetched_media", file_obj)

            # Bytes remain accessible on demand from SQLite cache
            self.assertEqual(cache.get_cached_media("new_1"), b"PAYLOAD_new_1")
            self.assertEqual(cache.get_cached_media("new_2"), b"PAYLOAD_new_2")

    def test_prefetch_media_cache_only_retries_failed_downloads_without_returning_bytes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=Path(tmpdir))
            self.addCleanup(cache.close)
            gs, _provider = self._make_provider_with_real_service(cache)

            attempts = {"f_retry": 0}

            def _flaky_download(file_id: str, _is_thumbnail: bool):
                attempts[file_id] += 1
                if attempts[file_id] == 1:
                    return None
                return b"RECOVERED"

            gs._download_file_media = _flaky_download

            async def _no_sleep(_delay):
                return None

            with patch.object(gu_mod.asyncio, "sleep", side_effect=_no_sleep):
                result = asyncio.run(
                    gs.prefetch_media(
                        ["f_retry"],
                        is_thumbnail=False,
                        cache_only=True,
                        mime_types={"f_retry": "image/jpeg"},
                    )
                )

            self.assertEqual(attempts["f_retry"], 2)
            self.assertEqual(result, {})
            self.assertEqual(cache.get_cached_media("f_retry"), b"RECOVERED")

    def test_prefetch_media_for_files_enforces_memory_budget(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=Path(tmpdir))
            self.addCleanup(cache.close)
            gs, provider = self._make_provider_with_real_service(cache)

            payload_a = b"A" * (600 * 1024)
            payload_b = b"B" * (600 * 1024)
            payloads = {"f_a": payload_a, "f_b": payload_b}
            gs._download_file_media = lambda fid, _is_thumb: payloads[fid]

            files = [
                {"id": "f_a", "name": "a.jpg"},
                {"id": "f_b", "name": "b.jpg"},
            ]

            with patch.object(gd_mod, "GDRIVE_PREFETCH_MAX_MEMORY_MB", 1):
                provider.prefetch_media_for_files(files, thumbnails_only=False)

            # 1 MB limit fits first 600 KB blob in RAM, skips attaching second 600 KB blob
            self.assertEqual(files[0].get("_prefetched_media"), payload_a)
            self.assertNotIn("_prefetched_media", files[1])

            # Both blobs remain safely stored in SQLite cache
            self.assertEqual(cache.get_cached_media("f_a"), payload_a)
            self.assertEqual(cache.get_cached_media("f_b"), payload_b)


if __name__ == "__main__":
    unittest.main()
