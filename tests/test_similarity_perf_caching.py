"""Tests for O(n) per-file image/hash caching and DriveCache SQLite connection reuse."""

import importlib
import math
import sqlite3
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

cache_mod = importlib.import_module("app.storage_providers.google_drive.cache_manager")
sim_mod = importlib.import_module("app.similarity")


class _FakeMatrix:
    def __init__(self, rows):
        self._rows = rows

    def __getitem__(self, idx):
        r, c = idx
        return self._rows[r][c]


class _FakeArray:
    def __init__(self, rows):
        self._data = rows
        self.ndim = 2
        self.shape = (len(rows), len(rows[0])) if rows else (0, 0)

    def astype(self, _dtype):
        return _FakeArray([[float(x) for x in row] for row in self._data])

    def __truediv__(self, scalar):
        return _FakeArray([[x / scalar for x in row] for row in self._data])

    def flatten(self):
        return [x for row in self._data for x in row]

    def mean(self):
        vals = self.flatten()
        return sum(vals) / len(vals)

    def __getitem__(self, idx):
        r, c = idx
        return self._data[r][c]


class _CountedImageFile:
    def __init__(self, file_id, arr=None, exc=None):
        self._id = file_id
        self._arr = arr
        self._exc = exc
        self.get_image_calls = 0

    def get_id(self):
        return self._id

    def get_path(self):
        return f"/tmp/{self._id}"

    def is_image_file(self):
        return True

    def get_image(self):
        self.get_image_calls += 1
        if self._exc is not None:
            raise self._exc
        return self._arr


class TestSimilarityPerfCaching(unittest.TestCase):
    """Verify O(n) image/hash decoding and thread-local SQLite connection pooling."""

    def _make_detector(self, tmpdir, max_structural=128):
        temp_cache = cache_mod.DriveCache(cache_dir=tmpdir)
        self.addCleanup(temp_cache.close)
        detector = sim_mod.SimilarityDetector(sim_mod.SimilarityConfig(threshold=0.8), cache_manager=temp_cache)
        detector._structural_cache_max_entries = max_structural
        return detector

    def _fake_cv2_and_np(self):
        def _resize(img, dsize, interpolation=None):
            w, h = dsize
            return _FakeArray([[float((r * w + c) % 256) for c in range(w)] for r in range(h)])

        def _std(vals):
            n = len(vals)
            mean = sum(vals) / n
            return math.sqrt(sum((v - mean) ** 2 for v in vals) / n)

        def _corrcoef(xs, ys):
            n = len(xs)
            mx, my = sum(xs) / n, sum(ys) / n
            num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
            den = math.sqrt(sum((a - mx) ** 2 for a in xs) * sum((b - my) ** 2 for b in ys))
            r = num / den if den != 0 else float("nan")
            return _FakeMatrix([[1.0, r], [r, 1.0]])

        return (
            types.SimpleNamespace(INTER_AREA=3, resize=_resize),
            types.SimpleNamespace(
                float64=float,
                std=_std,
                array_equal=lambda a, b: a == b,
                corrcoef=_corrcoef,
                isnan=math.isnan,
            ),
        )

    def test_perceptual_hash_decodes_each_image_once_across_all_pairs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            detector = self._make_detector(tmpdir)
            fake_cv2, fake_np = self._fake_cv2_and_np()
            files = [
                _CountedImageFile(f"img_{i}", arr=_FakeArray([[i, i + 1], [i + 2, i + 3]]))
                for i in range(4)
            ]
            broken = _CountedImageFile("broken", exc=OSError("corrupt image"))
            all_files = files + [broken]

            with patch.object(sim_mod, "cv2", fake_cv2), patch.object(sim_mod, "np", fake_np):
                for idx, f1 in enumerate(all_files):
                    for f2 in all_files[idx + 1:]:
                        detector._perceptual_hash_similarity(f1, f2)

            for f in all_files:
                self.assertEqual(f.get_image_calls, 1, f"{f.get_id()} decoded {f.get_image_calls} times")
            detector.cache_manager.close()

    def test_structural_image_cache_decodes_once_and_respects_lru_cap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            detector = self._make_detector(tmpdir, max_structural=2)
            fake_cv2, fake_np = self._fake_cv2_and_np()

            f1 = _CountedImageFile("s1", arr=types.SimpleNamespace(ndim=2, shape=(1000, 1000)))
            f2 = _CountedImageFile("s2", arr=types.SimpleNamespace(ndim=2, shape=(1000, 1000)))
            f3 = _CountedImageFile("s3", arr=types.SimpleNamespace(ndim=2, shape=(1000, 1000)))

            with patch.object(sim_mod, "cv2", fake_cv2), patch.object(sim_mod, "np", fake_np):
                detector._image_structural_similarity(f1, f2)
                detector._image_structural_similarity(f1, f2)
                self.assertEqual(f1.get_image_calls, 1)
                self.assertEqual(f2.get_image_calls, 1)

                # Touching s2 then inserting s3 (cap=2) evicts s1, keeps s2 and s3
                detector._image_structural_similarity(f2, f3)
                self.assertEqual(len(detector._structural_image_cache), 2)
                self.assertNotIn("s1", detector._structural_image_cache)
                self.assertIn("s2", detector._structural_image_cache)
                self.assertIn("s3", detector._structural_image_cache)
            detector.cache_manager.close()

    def test_drive_cache_reuses_thread_local_connection_and_isolates_threads(self):
        real_connect = sqlite3.connect
        connect_calls = []

        def _tracked_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            connect_calls.append(threading.get_ident())
            return conn

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(cache_mod.sqlite3, "connect", side_effect=_tracked_connect):
                cache = cache_mod.DriveCache(cache_dir=tmpdir)
                for i in range(10):
                    cache.cache_similarity_score(f"a{i}", f"b{i}", 0.9, config_key="c1", fingerprint_a="1", fingerprint_b="2")
                    self.assertEqual(
                        cache.get_similarity_score(f"a{i}", f"b{i}", config_key="c1", fingerprint_a="1", fingerprint_b="2"),
                        0.9,
                    )
                cache.delete_file_cache("a0")

                # Main thread opened SQLite exactly once across _init_db + 21 operations
                self.assertEqual(len(connect_calls), 1)

                # Separate worker thread gets its own thread-local connection cleanly
                worker_result = []

                def _worker():
                    worker_result.append(
                        cache.get_similarity_score("a1", "b1", config_key="c1", fingerprint_a="1", fingerprint_b="2")
                    )
                    cache.close()

                t = threading.Thread(target=_worker)
                t.start()
                t.join()

                self.assertEqual(worker_result, [0.9])
                self.assertEqual(len(connect_calls), 2)

                # Explicit close + subsequent call reconnects cleanly
                cache.close()
                self.assertEqual(
                    cache.get_similarity_score("a2", "b2", config_key="c1", fingerprint_a="1", fingerprint_b="2"),
                    0.9,
                )
                self.assertEqual(len(connect_calls), 3)
                cache.close()


if __name__ == "__main__":
    unittest.main()
