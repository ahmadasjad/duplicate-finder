"""Tests for shared BaseStorageProvider.get_similarity_explanation across providers."""

import importlib
import unittest

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

base_mod = importlib.import_module("app.storage_providers.base")
local_mod = importlib.import_module("app.storage_providers.local_filesystem")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")


class TestSimilarityExplanationProviders(unittest.TestCase):
    """Ensure both LocalFileSystemProvider and GoogleDriveProvider share explanation support."""

    def setUp(self):
        self.local_provider = local_mod.LocalFileSystemProvider.__new__(local_mod.LocalFileSystemProvider)
        self.gd_provider = gd_mod.GoogleDriveProvider.__new__(gd_mod.GoogleDriveProvider)

    def test_both_providers_expose_get_similarity_explanation(self):
        self.assertTrue(hasattr(self.local_provider, "get_similarity_explanation"))
        self.assertTrue(hasattr(self.gd_provider, "get_similarity_explanation"))

    def test_exact_mode_returns_identical_files_message(self):
        f1 = gd_mod.GoogleDriveFile(drive=None, id="1", name="a.txt", size=10, md5Checksum="same")
        f2 = gd_mod.GoogleDriveFile(drive=None, id="2", name="b.txt", size=10, md5Checksum="same")
        exact_filters = base_mod.ScanFilterOptions(enable_similarity_detection=False, similarity_threshold=1.0)

        self.assertEqual(
            self.gd_provider.get_similarity_explanation(f1, f2, exact_filters),
            "Identical files (same hash)",
        )
        self.assertEqual(
            self.local_provider.get_similarity_explanation(f1, f2, exact_filters),
            "Identical files (same hash)",
        )

    def test_similarity_mode_on_google_drive_files(self):
        sim_filters = base_mod.ScanFilterOptions(
            enable_similarity_detection=True,
            similarity_threshold=0.8,
            enable_content_similarity=True,
        )
        same_a = gd_mod.GoogleDriveFile(drive=None, id="1", name="a.txt", size=10, md5Checksum="same")
        same_b = gd_mod.GoogleDriveFile(drive=None, id="2", name="b.txt", size=10, md5Checksum="same")
        self.assertEqual(
            self.gd_provider.get_similarity_explanation(same_a, same_b, sim_filters),
            "Identical content (same hash)",
        )

        text_a = gd_mod.GoogleDriveFile(
            drive=None, id="3", name="doc1.txt", size=20, md5Checksum="h1", content=b"hello world similarity test"
        )
        text_b = gd_mod.GoogleDriveFile(
            drive=None, id="4", name="doc2.txt", size=20, md5Checksum="h2", content=b"hello world similarity tests"
        )
        explanation = self.gd_provider.get_similarity_explanation(text_a, text_b, sim_filters)
        self.assertIn("Text content similarity:", explanation)


if __name__ == "__main__":
    unittest.main()
