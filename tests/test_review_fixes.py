"""Regression tests for structural image candidate recall, file hash caching, and Drive hash fallback."""

import importlib
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

base_mod = importlib.import_module("app.storage_providers.base")
local_mod = importlib.import_module("app.storage_providers.local_filesystem")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")
sim_mod = importlib.import_module("app.similarity")


class _MemoryCache:
    """No-op similarity cache keeping unit tests isolated from SQLite."""

    def get_similarity_score(self, *_args, **_kwargs):
        return None

    def cache_similarity_score(self, *_args, **_kwargs):
        pass

    def close(self):
        pass


class _SyntheticImageFile(dict):
    """Minimal image file double with deterministic pixel arrays and optional phash."""

    def __init__(self, file_id: str, name: str, arr: np.ndarray, *, phash: int = 0):
        super().__init__({"id": file_id, "name": name})
        self._arr = arr
        self._phash = phash
        self.hash_calls = 0

    def get_id(self) -> str:
        return self["id"]

    def get_path(self) -> str:
        return f"/tmp/{self['name']}"

    def get_extension(self) -> str:
        return ".png"

    def get_name(self, with_extension: bool = True) -> str:
        if with_extension:
            return self["name"]
        return self["name"].rsplit(".", 1)[0]

    def get_file_hash(self):
        self.hash_calls += 1
        return f"uniq_{self['id']}"

    def is_image_file(self) -> bool:
        return True

    def is_text_file(self) -> bool:
        return False

    def get_image(self):
        return self._arr


class _CountedHashFile(dict):
    """File double tracking get_file_hash() invocations."""

    def __init__(self, file_id: str, name: str, file_hash: str, content: bytes):
        super().__init__({"id": file_id, "name": name, "size": len(content)})
        self._hash = file_hash
        self._content = content
        self.hash_calls = 0

    def get_id(self) -> str:
        return self["id"]

    def get_extension(self) -> str:
        return ".txt"

    def get_name(self, with_extension: bool = True) -> str:
        return self["name"] if with_extension else self["name"].rsplit(".", 1)[0]

    def get_file_hash(self):
        self.hash_calls += 1
        return self._hash

    def is_image_file(self) -> bool:
        return False

    def is_text_file(self) -> bool:
        return True

    def get_content(self, max_bytes=None):
        return self._content if max_bytes is None else self._content[:max_bytes]


def _pil_resize(img, dsize, interpolation=None):
    """Real bilinear/area-like resize backed by Pillow when cv2 is stubbed."""
    w, h = dsize
    pil_img = Image.fromarray(img.astype(np.uint8), mode="L")
    return np.array(pil_img.resize((w, h), Image.Resampling.BILINEAR))


class TestReviewFixes(unittest.TestCase):
    """Verify fixes for issues 1-3 from PR #9 review."""

    def test_structural_only_above_100_images_does_not_call_phash_and_preserves_matches(self):
        # Construct two structurally correlated 32x32 gradients (brightness-shifted) plus >100 orthogonal noise images.
        x = np.linspace(0, 120, 32, dtype=np.float32)
        y = np.linspace(0, 120, 32, dtype=np.float32)
        gx, gy = np.meshgrid(x, y)
        img_a = np.clip(gx + 0.5 * gy, 0, 255).astype(np.uint8)
        img_b = np.clip(0.8 * (gx + 0.5 * gy) + 30, 0, 255).astype(np.uint8)

        rng = np.random.default_rng(42)
        files = [
            _SyntheticImageFile("target_a", "a.png", img_a),
            _SyntheticImageFile("target_b", "b.png", img_b),
        ]
        for i in range(105):
            noise = rng.integers(0, 256, size=(32, 32), dtype=np.uint8)
            files.append(_SyntheticImageFile(f"noise_{i}", f"n_{i}.png", noise))

        cfg = sim_mod.SimilarityConfig(
            threshold=0.90,
            enable_perceptual_hash=False,
            enable_content_similarity=False,
            enable_image_similarity=True,
            enable_filename_similarity=False,
        )
        detector = sim_mod.SimilarityDetector(cfg, cache_manager=_MemoryCache())
        self.addCleanup(detector.close)

        fake_cv2 = types.SimpleNamespace(INTER_AREA=3, resize=_pil_resize)
        with (
            patch.object(sim_mod, "cv2", fake_cv2),
            patch.object(detector, "_calculate_perceptual_hash", side_effect=AssertionError("phash should not run")),
        ):
            groups = detector.find_similar_files(files)

        matched_sets = [{f.get_id() for f in grp} for grp in groups.values()]
        self.assertTrue(any({"target_a", "target_b"}.issubset(g) for g in matched_sets))

    def test_structural_matches_preserved_even_when_all_16_phash_nibbles_differ(self):
        # With both HASH_PERCEPTUAL and IMAGE_STRUCTURAL enabled above 100 images,
        # structural matches must not be dropped when perceptual hashes differ in every 4-bit nibble.
        base_grad = np.tile(np.arange(0, 256, 8, dtype=np.uint8), (32, 1))
        shifted_grad = np.clip(base_grad.astype(np.float32) * 0.9 + 15, 0, 255).astype(np.uint8)

        # Flip 1 bit in every single 4-bit nibble (Hamming distance 16, zero nibble collisions).
        phash_a = 0x0000000000000000
        phash_b = 0x1111111111111111

        rng = np.random.default_rng(99)
        files = [
            _SyntheticImageFile("s_a", "sa.png", base_grad, phash=phash_a),
            _SyntheticImageFile("s_b", "sb.png", shifted_grad, phash=phash_b),
        ]
        for i in range(105):
            noise = rng.integers(0, 256, size=(32, 32), dtype=np.uint8)
            files.append(_SyntheticImageFile(f"other_{i}", f"o_{i}.png", noise, phash=0x2222222222222222 ^ (i << 4)))

        cfg = sim_mod.SimilarityConfig(
            threshold=0.90,
            enable_perceptual_hash=True,
            enable_content_similarity=False,
            enable_image_similarity=True,
            enable_filename_similarity=False,
        )
        detector = sim_mod.SimilarityDetector(cfg, cache_manager=_MemoryCache())
        self.addCleanup(detector.close)

        fake_cv2 = types.SimpleNamespace(INTER_AREA=3, resize=_pil_resize)
        with (
            patch.object(sim_mod, "cv2", fake_cv2),
            patch.object(detector, "_calculate_perceptual_hash", side_effect=lambda f: f._phash),
        ):
            groups = detector.find_similar_files(files)

        matched_sets = [{f.get_id() for f in grp} for grp in groups.values()]
        self.assertTrue(any({"s_a", "s_b"}.issubset(g) for g in matched_sets))

    def test_local_file_hash_caches_by_stat_and_provider_reuses_exact_hash(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir) / "doc1.txt"
            p2 = Path(tmpdir) / "doc2.txt"
            p1.write_bytes(b"alpha beta gamma delta\n" * 20)
            p2.write_bytes(b"alpha beta gamma epsilon\n" * 20)

            lf = local_mod.LocalFile({"path": str(p1), "id": str(p1)})

            read_counts = 0
            real_open = open

            def _counting_open(path, *args, **kwargs):
                nonlocal read_counts
                if str(path) == str(p1) and args and "rb" in args[0]:
                    read_counts += 1
                return real_open(path, *args, **kwargs)

            with patch("builtins.open", side_effect=_counting_open):
                h1 = lf.get_file_hash()
                h2 = lf.get_file_hash()
                h3 = lf.get_file_hash()

            self.assertEqual(h1, h2)
            self.assertEqual(h2, h3)
            self.assertEqual(read_counts, 1)

            # Modifying the file on disk invalidates the stat-keyed hash cache
            p1.write_bytes(b"completely different content now!")
            stat = os.stat(p1)
            os.utime(p1, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            with patch("builtins.open", side_effect=_counting_open):
                h_updated = lf.get_file_hash()
            self.assertNotEqual(h_updated, h1)
            self.assertEqual(read_counts, 2)

            # End-to-end provider find_duplicates() hashes each file once across exact + similarity phases
            shared_body = b"alpha beta gamma shared line\n" * 15
            p1.write_bytes(shared_body + b"v1\n")
            p2.write_bytes(shared_body + b"v2\n")
            p3 = Path(tmpdir) / "doc3.txt"
            p3.write_bytes(shared_body + b"v3\n")

            provider = local_mod.LocalFileSystemProvider()
            lf1 = local_mod.LocalFile({"path": str(p1), "id": str(p1)})
            lf2 = local_mod.LocalFile({"path": str(p2), "id": str(p2)})
            lf3 = local_mod.LocalFile({"path": str(p3), "id": str(p3)})
            filters = base_mod.ScanFilterOptions(
                enable_similarity_detection=True,
                similarity_threshold=0.80,
                enable_perceptual_hash=False,
                enable_content_similarity=True,
                enable_image_similarity=False,
            )

            md5_calls = 0
            real_md5 = local_mod.hashlib.md5

            def _counting_md5(*args, **kwargs):
                nonlocal md5_calls
                md5_calls += 1
                return real_md5(*args, **kwargs)

            orig_cls = sim_mod.SimilarityDetector
            with (
                patch.object(base_mod, "SimilarityDetector", side_effect=lambda cfg: orig_cls(cfg, cache_manager=_MemoryCache())),
                patch.object(local_mod.hashlib, "md5", side_effect=_counting_md5),
            ):
                groups = provider.find_duplicates([lf1, lf2, lf3], filters)

            self.assertEqual(len(groups), 1)
            # Each of the 3 files is MD5-hashed exactly once across exact + pairwise similarity phases
            self.assertEqual(md5_calls, 3)

    def test_similarity_detector_caches_file_hash_once_per_scan(self):
        files = [
            _CountedHashFile(f"f{i}", f"file_{i}.txt", f"hash_{i}", f"unique content {i}!".encode())
            for i in range(6)
        ]
        cfg = sim_mod.SimilarityConfig(
            threshold=0.90,
            enable_perceptual_hash=False,
            enable_content_similarity=True,
            enable_image_similarity=False,
        )
        detector = sim_mod.SimilarityDetector(cfg, cache_manager=_MemoryCache())
        self.addCleanup(detector.close)

        detector.find_similar_files(files)
        for f in files:
            self.assertEqual(f.hash_calls, 1)
        self.assertIsNone(detector._file_hash_cache)

    def test_gdrive_file_get_file_hash_handles_missing_md5_and_none_size(self):
        # Missing md5Checksum + size=None must not raise TypeError and must return None
        no_hash_none_size = gd_mod.GoogleDriveFile(drive=None, id="g0", name="report.pdf", size=None)
        self.assertIsNone(no_hash_none_size.get_file_hash())

        # Present md5Checksum is returned as a string
        with_md5 = gd_mod.GoogleDriveFile(drive=None, id="g1", name="report.pdf", size=100, md5Checksum="abc123")
        self.assertEqual(with_md5.get_file_hash(), "abc123")

        # Two non-MD5 files with identical name & size but different content must NOT be treated as exact matches
        g_a = gd_mod.GoogleDriveFile(
            drive=None,
            id="ga",
            name="notes.txt",
            size=20,
            content=b"AAAAAAAAAAAAAAAAAAAA",
        )
        g_b = gd_mod.GoogleDriveFile(
            drive=None,
            id="gb",
            name="notes.txt",
            size=20,
            content=b"ZZZZZZZZZZZZZZZZZZZZ",
        )
        cfg = sim_mod.SimilarityConfig(
            threshold=0.90,
            enable_perceptual_hash=False,
            enable_content_similarity=True,
            enable_image_similarity=False,
            enable_filename_similarity=False,
        )
        detector = sim_mod.SimilarityDetector(cfg, cache_manager=_MemoryCache())
        self.addCleanup(detector.close)

        self.assertFalse(detector._files_have_same_hash(g_a, g_b))
        self.assertEqual(detector.get_similarity_score(g_a, g_b), 0.0)
        self.assertNotEqual(detector.get_similarity_explanation(g_a, g_b), "Identical content (same hash)")


if __name__ == "__main__":
    unittest.main()
