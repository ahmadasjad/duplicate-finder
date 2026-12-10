"""Tests ensuring FILENAME_FUZZY, CONTENT_BINARY, and GoogleDriveFile.get_content() are reachable."""

import importlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

base_mod = importlib.import_module("app.storage_providers.base")
local_mod = importlib.import_module("app.storage_providers.local_filesystem")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")
sim_mod = importlib.import_module("app.similarity")


class _MemoryCache:
    """No-op SQLite cache double for similarity unit tests."""

    def get_similarity_score(self, *_args, **_kwargs):
        return None

    def cache_similarity_score(self, *_args, **_kwargs):
        pass

    def close(self):
        pass


class TestSimilarityMethodsReachability(unittest.TestCase):
    """Verify filename/binary toggles, all-unchecked defaults, and Drive content retrieval."""

    def test_similarity_config_derives_methods_from_toggles_with_default_fallback(self):
        # 1) Enabling filename similarity activates FILENAME_FUZZY automatically
        cfg_fn = sim_mod.SimilarityConfig(
            threshold=0.85,
            enable_perceptual_hash=False,
            enable_content_similarity=False,
            enable_image_similarity=False,
            enable_filename_similarity=True,
        )
        self.assertEqual(
            cfg_fn.methods,
            [sim_mod.SimilarityMethod.HASH_EXACT, sim_mod.SimilarityMethod.FILENAME_FUZZY],
        )

        # 2) Enabling content similarity activates both CONTENT_TEXT and CONTENT_BINARY
        cfg_content = sim_mod.SimilarityConfig(
            threshold=0.85,
            enable_perceptual_hash=False,
            enable_content_similarity=True,
            enable_image_similarity=False,
            enable_filename_similarity=False,
        )
        self.assertEqual(
            cfg_content.methods,
            [
                sim_mod.SimilarityMethod.HASH_EXACT,
                sim_mod.SimilarityMethod.CONTENT_TEXT,
                sim_mod.SimilarityMethod.CONTENT_BINARY,
            ],
        )

        # 3) Selecting nothing falls back to HASH_EXACT, HASH_PERCEPTUAL, CONTENT_TEXT, IMAGE_STRUCTURAL
        cfg_none = sim_mod.SimilarityConfig(
            threshold=0.85,
            enable_perceptual_hash=False,
            enable_content_similarity=False,
            enable_image_similarity=False,
            enable_filename_similarity=False,
        )
        self.assertEqual(
            cfg_none.methods,
            [
                sim_mod.SimilarityMethod.HASH_EXACT,
                sim_mod.SimilarityMethod.HASH_PERCEPTUAL,
                sim_mod.SimilarityMethod.CONTENT_TEXT,
                sim_mod.SimilarityMethod.IMAGE_STRUCTURAL,
            ],
        )
        detector = sim_mod.SimilarityDetector(cfg_none, cache_manager=_MemoryCache())
        self.addCleanup(detector.close)
        for m in (
            sim_mod.SimilarityMethod.HASH_EXACT,
            sim_mod.SimilarityMethod.HASH_PERCEPTUAL,
            sim_mod.SimilarityMethod.CONTENT_TEXT,
            sim_mod.SimilarityMethod.IMAGE_STRUCTURAL,
        ):
            self.assertTrue(detector._is_method_enabled(m))
        self.assertFalse(detector._is_method_enabled(sim_mod.SimilarityMethod.CONTENT_BINARY))
        self.assertFalse(detector._is_method_enabled(sim_mod.SimilarityMethod.FILENAME_FUZZY))

        # 4) Explicit methods list is preserved verbatim
        explicit = [sim_mod.SimilarityMethod.FILENAME_FUZZY]
        cfg_explicit = sim_mod.SimilarityConfig(methods=explicit)
        self.assertIs(cfg_explicit.methods, explicit)

    def test_provider_detects_and_explains_filename_similarity_when_enabled(self):
        provider = local_mod.LocalFileSystemProvider()
        f1 = local_mod.LocalFile({"path": "/tmp/quarterly_report_2025.pdf", "id": "f1"})
        f2 = local_mod.LocalFile({"path": "/tmp/quarterly_report_2025.txt", "id": "f2"})

        filters = base_mod.ScanFilterOptions(
            enable_similarity_detection=True,
            similarity_threshold=0.90,
            enable_perceptual_hash=False,
            enable_content_similarity=False,
            enable_image_similarity=False,
            enable_filename_similarity=True,
        )

        # Force distinct exact hashes without needing real files on disk
        f1.get_file_hash = lambda: "h1"
        f2.get_file_hash = lambda: "h2"

        original_cls = sim_mod.SimilarityDetector

        def _make_detector(cfg):
            return original_cls(cfg, cache_manager=_MemoryCache())

        with patch.object(base_mod, "SimilarityDetector", side_effect=_make_detector):
            groups = provider.find_duplicates_similar([f1, f2], filters, exact_groups={})
            explanation = provider.get_similarity_explanation(f1, f2, filters)

        self.assertEqual(len(groups), 1)
        group = next(iter(groups.values()))
        self.assertEqual(
            [f.get_id() for f in group],
            ["/tmp/quarterly_report_2025.pdf", "/tmp/quarterly_report_2025.txt"],
        )
        self.assertIn("Filename similarity:", explanation)

    def test_binary_content_similarity_reachable_and_skips_image_and_text_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir) / "archive_a.bin"
            p2 = Path(tmpdir) / "archive_b.bin"
            payload1 = b"\x00\x01\x02\x03" * 25
            payload2 = payload1[:-2] + b"\xff\xfe"
            p1.write_bytes(payload1)
            p2.write_bytes(payload2)

            b1 = local_mod.LocalFile({"path": str(p1), "id": str(p1)})
            b2 = local_mod.LocalFile({"path": str(p2), "id": str(p2)})

            filters = base_mod.ScanFilterOptions(
                enable_similarity_detection=True,
                similarity_threshold=0.95,
                enable_perceptual_hash=False,
                enable_content_similarity=True,
                enable_image_similarity=False,
                enable_filename_similarity=False,
            )

            provider = local_mod.LocalFileSystemProvider()
            orig_cls = sim_mod.SimilarityDetector
            with patch.object(base_mod, "SimilarityDetector", side_effect=lambda cfg: orig_cls(cfg, cache_manager=_MemoryCache())):
                groups = provider.find_duplicates_similar([b1, b2], filters, exact_groups={})
                explanation = provider.get_similarity_explanation(b1, b2, filters)

            self.assertEqual(len(groups), 1)
            self.assertIn("Binary content similarity:", explanation)

            # Image and text files are excluded from raw binary byte-overlap comparison
            detector = orig_cls(
                sim_mod.SimilarityConfig(
                    threshold=0.80,
                    enable_perceptual_hash=False,
                    enable_content_similarity=True,
                    enable_image_similarity=False,
                ),
                cache_manager=_MemoryCache(),
            )
            self.addCleanup(detector.close)

            img1 = local_mod.LocalFile({"path": str(p1) + ".jpg", "id": "i1"})
            img2 = local_mod.LocalFile({"path": str(p2) + ".jpg", "id": "i2"})
            txt1 = local_mod.LocalFile({"path": str(p1) + ".txt", "id": "t1"})
            txt2 = local_mod.LocalFile({"path": str(p2) + ".txt", "id": "t2"})
            self.assertEqual(detector._binary_content_similarity(img1, img2), 0.0)
            self.assertEqual(detector._binary_content_similarity(txt1, txt2), 0.0)

    def test_gdrive_file_get_content_uses_media_service_without_mutating_prefetched_media(self):
        # 1) Prefers 'content' key when populated
        f_content = gd_mod.GoogleDriveFile(drive=None, id="g1", name="a.bin", content=b"HELLO_WORLD")
        self.assertEqual(f_content.get_content(max_bytes=5), b"HELLO")

        # 2) Falls back to '_prefetched_media' if already provided
        f_prefetched = gd_mod.GoogleDriveFile(drive=None, id="g2", name="b.bin", _prefetched_media=b"PREFETCHED")
        self.assertEqual(f_prefetched.get_content(max_bytes=4), b"PREF")

        # 3) Falls back to drive.get_file_media without pinning '_prefetched_media' in RAM
        drive = MagicMock()
        drive.get_file_media.return_value = b"FROM_SQLITE_CACHE"
        f_remote = gd_mod.GoogleDriveFile(drive=drive, id="g3", name="notes.txt")

        self.assertEqual(f_remote.get_content(max_bytes=0), b"")
        drive.get_file_media.assert_not_called()

        self.assertEqual(f_remote.get_content(max_bytes=11), b"FROM_SQLITE")
        drive.get_file_media.assert_called_once_with(file_id="g3")
        self.assertNotIn("_prefetched_media", f_remote)

        # Non-bytes return (e.g., MagicMock default or error) safely returns None
        bad_drive = MagicMock()
        bad_drive.get_file_media.return_value = object()
        f_bad = gd_mod.GoogleDriveFile(drive=bad_drive, id="g4", name="bad.txt")
        self.assertIsNone(f_bad.get_content())


if __name__ == "__main__":
    unittest.main()
