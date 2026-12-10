"""Tests for similarity_cache cross-config isolation, file fingerprinting, and NULL timestamps."""

import contextlib
import importlib
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

cache_mod = importlib.import_module("app.storage_providers.google_drive.cache_manager")
sim_mod = importlib.import_module("app.similarity")
local_mod = importlib.import_module("app.storage_providers.local_filesystem")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")


class TestSimilarityCachePoisoning(unittest.TestCase):
    """Verify cache key scoping by config and file version fingerprints."""

    def test_threshold_and_method_changes_do_not_poison_cached_scores(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=tmpdir)
            self.addCleanup(cache.close)
            f1 = gd_mod.GoogleDriveFile(drive=None, id="a", name="a.txt", size=10, md5Checksum="m1")
            f2 = gd_mod.GoogleDriveFile(drive=None, id="b", name="b.txt", size=10, md5Checksum="m2")

            # Low-threshold detector exits early / produces 0.75
            det_low = sim_mod.SimilarityDetector(sim_mod.SimilarityConfig(threshold=0.7), cache_manager=cache)
            with patch.object(det_low, "_calculate_similarity", return_value=0.75) as calc_low:
                self.assertEqual(det_low.get_similarity_score(f1, f2), 0.75)
                self.assertEqual(det_low.get_similarity_score(f2, f1), 0.75)
                self.assertEqual(calc_low.call_count, 1)

            # Higher-threshold detector must NOT reuse 0.75 from the 0.70 config
            det_high = sim_mod.SimilarityDetector(sim_mod.SimilarityConfig(threshold=0.95), cache_manager=cache)
            with patch.object(det_high, "_calculate_similarity", return_value=0.98) as calc_high:
                self.assertEqual(det_high.get_similarity_score(f1, f2), 0.98)
                self.assertEqual(calc_high.call_count, 1)

            # Different enabled methods under the same threshold must also miss
            det_no_img = sim_mod.SimilarityDetector(
                sim_mod.SimilarityConfig(threshold=0.95, enable_image_similarity=False),
                cache_manager=cache,
            )
            with patch.object(det_no_img, "_calculate_similarity", return_value=0.40) as calc_diff:
                self.assertEqual(det_no_img.get_similarity_score(f1, f2), 0.40)
                self.assertEqual(calc_diff.call_count, 1)

    def test_local_file_edit_invalidates_cached_score(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = os.path.join(tmpdir, "one.txt")
            p2 = os.path.join(tmpdir, "two.txt")
            with open(p1, "w", encoding="utf-8") as f:
                f.write("original one")
            with open(p2, "w", encoding="utf-8") as f:
                f.write("original two")

            cache = cache_mod.DriveCache(cache_dir=os.path.join(tmpdir, "cache"))
            self.addCleanup(cache.close)
            det = sim_mod.SimilarityDetector(sim_mod.SimilarityConfig(threshold=0.8), cache_manager=cache)

            lf1 = local_mod.LocalFile({"path": p1, "id": p1})
            lf2 = local_mod.LocalFile({"path": p2, "id": p2})

            with patch.object(det, "_calculate_similarity", side_effect=[0.6, 0.99]) as calc_mock:
                self.assertEqual(det.get_similarity_score(lf1, lf2), 0.6)
                self.assertEqual(det.get_similarity_score(lf1, lf2), 0.6)
                self.assertEqual(calc_mock.call_count, 1)

                # Modify p2 on disk (changes size and mtime_ns)
                with open(p2, "w", encoding="utf-8") as f:
                    f.write("edited content with new length")
                stat = os.stat(p2)
                os.utime(p2, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

                self.assertEqual(det.get_similarity_score(lf1, lf2), 0.99)
                self.assertEqual(calc_mock.call_count, 2)

    def test_gdrive_metadata_change_invalidates_cached_score(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=tmpdir)
            self.addCleanup(cache.close)
            det = sim_mod.SimilarityDetector(sim_mod.SimilarityConfig(threshold=0.8), cache_manager=cache)

            f1 = gd_mod.GoogleDriveFile(drive=None, id="1", name="a.jpg", size=100, md5Checksum="hash1")
            f2_v1 = gd_mod.GoogleDriveFile(drive=None, id="2", name="b.jpg", size=100, md5Checksum="hash2")
            f2_v2 = gd_mod.GoogleDriveFile(drive=None, id="2", name="b.jpg", size=120, md5Checksum="hash2_v2")

            with patch.object(det, "_calculate_similarity", side_effect=[0.85, 0.25]) as calc_mock:
                self.assertEqual(det.get_similarity_score(f1, f2_v1), 0.85)
                self.assertEqual(det.get_similarity_score(f1, f2_v1), 0.85)
                self.assertEqual(det.get_similarity_score(f1, f2_v2), 0.25)
                self.assertEqual(calc_mock.call_count, 2)

    def test_reversed_pair_preserves_fingerprints_and_null_timestamp_is_handled(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = cache_mod.DriveCache(cache_dir=tmpdir)
            self.addCleanup(cache.close)
            cache.cache_similarity_score("z_id", "a_id", 0.88, config_key="cfg1", fingerprint_a="fp_z", fingerprint_b="fp_a")

            # Swapped query order matches stored normalized fingerprints
            self.assertEqual(
                cache.get_similarity_score("a_id", "z_id", config_key="cfg1", fingerprint_a="fp_a", fingerprint_b="fp_z"),
                0.88,
            )
            # Mismatched fingerprint invalidates
            self.assertIsNone(
                cache.get_similarity_score("a_id", "z_id", config_key="cfg1", fingerprint_a="fp_a_new", fingerprint_b="fp_z")
            )

            # Simulate a table with nullable timestamp and a NULL row
            cache.close()
            with contextlib.closing(sqlite3.connect(cache.db_path)) as conn, conn:
                conn.execute("DROP TABLE similarity_cache")
                conn.execute("""
                    CREATE TABLE similarity_cache (
                        file_a TEXT NOT NULL,
                        file_b TEXT NOT NULL,
                        config_key TEXT NOT NULL DEFAULT '',
                        fingerprint_a TEXT NOT NULL DEFAULT '',
                        fingerprint_b TEXT NOT NULL DEFAULT '',
                        similarity REAL NOT NULL,
                        timestamp INTEGER,
                        PRIMARY KEY (file_a, file_b, config_key)
                    )
                """)
                conn.execute(
                    "INSERT INTO similarity_cache VALUES ('a', 'b', 'cfg', 'fp1', 'fp2', 0.9, NULL)"
                )

            self.assertIsNone(
                cache.get_similarity_score("a", "b", config_key="cfg", fingerprint_a="fp1", fingerprint_b="fp2")
            )
            with contextlib.closing(sqlite3.connect(cache.db_path)) as conn:
                remaining = conn.execute("SELECT COUNT(*) FROM similarity_cache").fetchone()[0]
            self.assertEqual(remaining, 0)

    def test_legacy_table_migration_and_delete_file_cache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "gdrive_cache.db")
            with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("""
                    CREATE TABLE similarity_cache (
                        file_a TEXT NOT NULL,
                        file_b TEXT NOT NULL,
                        similarity REAL NOT NULL,
                        timestamp INTEGER,
                        PRIMARY KEY (file_a, file_b)
                    )
                """)
                conn.execute("INSERT INTO similarity_cache VALUES ('a', 'b', 0.99, 9999999999)")

            # Initializing DriveCache upgrades schema and drops legacy unkeyed rows
            cache = cache_mod.DriveCache(cache_dir=tmpdir)
            self.addCleanup(cache.close)
            self.assertIsNone(cache.get_similarity_score("a", "b", config_key="cfg1"))

            cache.cache_similarity_score("file_1", "file_2", 0.9, config_key="cfg1", fingerprint_a="1", fingerprint_b="2")
            cache.cache_similarity_score("file_1", "file_2", 0.7, config_key="cfg2", fingerprint_a="1", fingerprint_b="2")
            cache.cache_similarity_score("file_2", "file_3", 0.8, config_key="cfg1", fingerprint_a="2", fingerprint_b="3")

            cache.delete_file_cache("file_1")
            self.assertIsNone(cache.get_similarity_score("file_1", "file_2", config_key="cfg1", fingerprint_a="1", fingerprint_b="2"))
            self.assertIsNone(cache.get_similarity_score("file_1", "file_2", config_key="cfg2", fingerprint_a="1", fingerprint_b="2"))
            self.assertEqual(
                cache.get_similarity_score("file_2", "file_3", config_key="cfg1", fingerprint_a="2", fingerprint_b="3"),
                0.8,
            )


if __name__ == "__main__":
    unittest.main()
