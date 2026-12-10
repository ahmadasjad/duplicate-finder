"""Tests for thread-safe GoogleService clients and concurrent prefetch_media execution."""

import asyncio
import importlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

cache_mod = importlib.import_module("app.storage_providers.google_drive.cache_manager")
gu_mod = importlib.import_module("app.storage_providers.google_drive.google_utils")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")


class TestGoogleDrivePrefetchConcurrency(unittest.TestCase):
    """Verify concurrency control, per-thread API clients, and clean resource teardown."""

    def test_prefetch_media_honors_concurrency_parameter(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=Path(tmpdir))
            self.addCleanup(cache.close)

            gs = gu_mod.GoogleService.__new__(gu_mod.GoogleService)
            gs.drive_cache = cache
            gs.service = object()

            # 1) concurrency=3 actually runs 3 downloads concurrently (barrier(3) passes)
            barrier = threading.Barrier(3, timeout=3.0)
            in_flight = 0
            max_in_flight = 0
            state_lock = threading.Lock()

            def _parallel_download(file_id: str, _is_thumb: bool):
                nonlocal in_flight, max_in_flight
                with state_lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                try:
                    barrier.wait()
                    return f"DATA_{file_id}".encode("utf-8")
                finally:
                    with state_lock:
                        in_flight -= 1

            gs._download_file_media = _parallel_download
            progress_events = []
            results = asyncio.run(
                gs.prefetch_media(
                    ["a", "b", "c"],
                    is_thumbnail=False,
                    concurrency=3,
                    progress_callback=lambda p, s: progress_events.append((p, s)),
                )
            )

            self.assertEqual(max_in_flight, 3)
            self.assertEqual(results, {"a": b"DATA_a", "b": b"DATA_b", "c": b"DATA_c"})
            self.assertEqual([round(p, 4) for p, _ in progress_events], [round(1 / 3, 4), round(2 / 3, 4), 1.0])

            # 2) concurrency=1 strictly serializes downloads
            max_serial_in_flight = 0
            serial_in_flight = 0

            def _serial_download(file_id: str, _is_thumb: bool):
                nonlocal serial_in_flight, max_serial_in_flight
                with state_lock:
                    serial_in_flight += 1
                    max_serial_in_flight = max(max_serial_in_flight, serial_in_flight)
                try:
                    return f"S_{file_id}".encode("utf-8")
                finally:
                    with state_lock:
                        serial_in_flight -= 1

            gs._download_file_media = _serial_download
            serial_results = asyncio.run(
                gs.prefetch_media(["d", "e", "f"], concurrency=1)
            )
            self.assertEqual(max_serial_in_flight, 1)
            self.assertEqual(serial_results, {"d": b"S_d", "e": b"S_e", "f": b"S_f"})

    def test_thread_local_service_built_per_worker_thread_when_credentials_present(self):
        gs = gu_mod.GoogleService.__new__(gu_mod.GoogleService)
        gs.credentials = object()
        gs.service = None
        created_by_tid = {}
        build_calls = []

        def _fake_build(_api, _version, credentials=None):
            tid = threading.get_ident()
            client = ("client", tid, len(build_calls))
            build_calls.append((tid, credentials))
            created_by_tid[tid] = client
            return client

        with patch("googleapiclient.discovery.build", side_effect=_fake_build):
            self.assertTrue(gs._build_service())
            main_service, main_guard = gs._get_thread_service()
            # nullcontext allows parallel independent thread clients without lock bottleneck
            with main_guard:
                pass
            self.assertEqual(main_service, gs.service)

            worker_results = []

            def _worker():
                svc1, guard1 = gs._get_thread_service()
                svc2, _ = gs._get_thread_service()
                with guard1:
                    worker_results.append((threading.get_ident(), svc1, svc2))

            threads = [threading.Thread(target=_worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        # Creator thread + 2 worker threads => 3 isolated clients; repeat calls on same thread reuse client
        self.assertEqual(len(build_calls), 3)
        self.assertEqual(len(worker_results), 2)
        for tid, svc1, svc2 in worker_results:
            self.assertIs(svc1, svc2)
            self.assertIsNot(svc1, gs.service)
            self.assertEqual(svc1, created_by_tid[tid])
        self.assertNotEqual(worker_results[0][1], worker_results[1][1])

    def test_injected_service_without_credentials_is_synchronized(self):
        gs = gu_mod.GoogleService.__new__(gu_mod.GoogleService)
        active = 0
        overlap_detected = False
        probe_lock = threading.Lock()

        class _CountingService:
            def files(self):
                return self

            def get(self, **_kwargs):
                class _Exec:
                    def execute(self_inner):
                        nonlocal active, overlap_detected
                        with probe_lock:
                            active += 1
                            if active > 1:
                                overlap_detected = True
                        try:
                            threading.Event().wait(0.03)
                            return {"size": "10", "id": "x"}
                        finally:
                            with probe_lock:
                                active -= 1

                return _Exec()

            def get_media(self, **_kwargs):
                class _Exec:
                    def execute(self_inner):
                        return b"BYTES"

                return _Exec()

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=Path(tmpdir))
            self.addCleanup(cache.close)
            gs.drive_cache = cache
            gs.service = _CountingService()
            gs.credentials = None

            results = asyncio.run(gs.prefetch_media(["x1", "x2", "x3"], concurrency=3))
            self.assertFalse(overlap_detected)
            self.assertEqual(results, {"x1": b"BYTES", "x2": b"BYTES", "x3": b"BYTES"})

    def test_run_coroutine_inside_active_loop_closes_worker_sqlite_connections(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=Path(tmpdir))
            self.addCleanup(cache.close)

            provider = gd_mod.GoogleDriveProvider.__new__(gd_mod.GoogleDriveProvider)
            provider.google_service = gu_mod.GoogleService.__new__(gu_mod.GoogleService)
            provider.google_service.drive_cache = cache

            async def _db_work():
                cache.cache_media("in_loop", "text/plain", b"hi")
                return cache.get_cached_media("in_loop")

            async def _outer_running_loop():
                return provider._run_coroutine(_db_work())

            value = asyncio.run(_outer_running_loop())
            self.assertEqual(value, b"hi")
            self.assertEqual([tid for tid, _ in cache._thread_conns], [threading.get_ident()])
            cache.close()
            self.assertEqual(cache._thread_conns, [])


if __name__ == "__main__":
    unittest.main()
