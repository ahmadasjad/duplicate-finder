"""Tests for SimilarityDetector._find_similar_files_optimized (>100 files)."""

import importlib
import unittest
from typing import Optional

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

sim_mod = importlib.import_module("app.similarity")


class _MemorySimilarityCache:
    """No-op similarity cache keeping unit tests isolated from SQLite."""

    def get_similarity_score(self, *_args, **_kwargs):
        return None

    def cache_similarity_score(self, *_args, **_kwargs):
        pass

    def close(self):
        pass


class _SyntheticFile(dict):
    """Lightweight file double supporting image, text, binary, and filename similarity."""

    def __init__(
        self,
        file_id: str,
        name: str,
        *,
        file_hash: Optional[str] = None,
        content: Optional[bytes] = None,
        size: Optional[int] = None,
        phash: Optional[int] = None,
    ):
        data = {"id": file_id, "name": name}
        if size is not None:
            data["size"] = size
        elif content is not None:
            data["size"] = len(content)
        super().__init__(data)
        self._file_hash = file_hash or f"h_{file_id}"
        self._content = content
        self._phash = phash

    def get_id(self) -> str:
        return self["id"]

    def get_extension(self) -> str:
        dot = self["name"].rfind(".")
        return self["name"][dot:].lower() if dot >= 0 else ""

    def get_name(self, with_extension: bool = True) -> str:
        if with_extension:
            return self["name"]
        dot = self["name"].rfind(".")
        return self["name"][:dot] if dot >= 0 else self["name"]

    def get_file_hash(self) -> str:
        return self._file_hash

    def is_image_file(self) -> bool:
        return self.get_extension() in {".jpg", ".jpeg", ".png", ".webp"}

    def is_text_file(self) -> bool:
        return self.get_extension() in {".txt", ".md", ".py", ".log"}

    def get_content(self, max_bytes: Optional[int] = None) -> Optional[bytes]:
        if self._content is None:
            return None
        if max_bytes is None:
            return self._content
        return self._content[:max_bytes]

    def get_image(self):
        return None


class TestOptimizedClusteringRecall(unittest.TestCase):
    """Verify >100-file optimized mode does not drop cross-type, top-bit, or bin-edge matches."""

    def test_cross_extension_filename_match_above_optimization_threshold(self):
        files = [
            _SyntheticFile("target_txt", "quarterly_budget_report.txt"),
            _SyntheticFile("target_pdf", "quarterly_budget_report.pdf"),
            _SyntheticFile("target_img", "quarterly_budget_report_v2.png"),
        ]
        # Add unrelated files across types so total exceeds _optimization_threshold (100)
        for i in range(110):
            ext = (".txt", ".jpg", ".bin")[i % 3]
            files.append(_SyntheticFile(f"pad_{i}", f"filler_item_{i:04d}{ext}"))

        config = sim_mod.SimilarityConfig(
            threshold=0.90,
            methods=[sim_mod.SimilarityMethod.FILENAME_FUZZY],
            enable_filename_similarity=True,
        )
        detector = sim_mod.SimilarityDetector(config, cache_manager=_MemorySimilarityCache())
        self.addCleanup(detector.close)

        emitted = []
        groups = detector.find_similar_files(files, update_progress=lambda p, _s="": emitted.append(p))

        matched_ids = [ {f.get_id() for f in grp} for grp in groups.values() ]
        self.assertTrue(any({"target_txt", "target_pdf"}.issubset(g) for g in matched_ids))
        self.assertTrue(emitted)
        self.assertEqual(emitted, sorted(emitted))
        self.assertGreaterEqual(emitted[0], 0.0)
        self.assertLessEqual(emitted[-1], 1.0)

    def test_single_top_row_phash_bit_flip_matches_above_100_images(self):
        base_hash = 0x123456789ABCDEF0
        # Flip bit 0 (inside the first 8 bits / top row that previously broke tuple(vector[:8]))
        flipped_top_bit = base_hash ^ 0x1

        files = [
            _SyntheticFile("img_a", "a.jpg", phash=base_hash),
            _SyntheticFile("img_b", "b.jpg", phash=flipped_top_bit),
        ]
        # Generate >100 distant image hashes (spread > 15 bits away across bands)
        for i in range(110):
            distant_hash = int(f"{(i + 1) * 0x0F1E2D3C4B5A6978 & ((1 << 64) - 1)}") ^ 0xA5A5A5A55A5A5A5A
            # Guarantee distant hash differs substantially from base_hash
            if sim_mod.SimilarityDetector._bit_count(distant_hash ^ base_hash) < 20:
                distant_hash ^= 0x00FF00FF00FF00FF
            files.append(_SyntheticFile(f"img_noise_{i}", f"noise_{i}.jpg", phash=distant_hash))

        config = sim_mod.SimilarityConfig(
            threshold=0.90,
            methods=[sim_mod.SimilarityMethod.HASH_PERCEPTUAL],
            enable_perceptual_hash=True,
            enable_image_similarity=False,
        )
        detector = sim_mod.SimilarityDetector(config, cache_manager=_MemorySimilarityCache())
        self.addCleanup(detector.close)
        detector._calculate_perceptual_hash = lambda f: f._phash

        groups = detector.find_similar_files(files)
        matched_ids = [{f.get_id() for f in grp} for grp in groups.values()]
        self.assertEqual(matched_ids, [{"img_a", "img_b"}])

    def test_text_1000_char_boundary_and_binary_100kb_boundary_matches_preserved(self):
        # Straddles old int(len/10000 * 10) == int(len/1000) boundary at 1000 chars
        text_999 = (b"alpha beta gamma " * 60)[:999]
        text_1001 = text_999 + b"!!"

        files = [
            _SyntheticFile("t_999", "doc_a.txt", content=text_999),
            _SyntheticFile("t_1001", "doc_b.txt", content=text_1001),
        ]
        # Straddles old int(size_mb * 10) == int(size / 100KB) boundary at 102,400 bytes
        bin_99kb = b"\xAA\xBB\xCC\xDD" * (99 * 256)
        bin_101kb = bin_99kb + (b"\xEE" * (2 * 1024))
        files.extend([
            _SyntheticFile("b_99kb", "blob_a.bin", content=bin_99kb),
            _SyntheticFile("b_101kb", "blob_b.bin", content=bin_101kb),
        ])

        # Add >100 Google Drive-style None-content files and distinct sized fillers
        for i in range(60):
            files.append(
                _SyntheticFile(
                    f"txt_pad_{i}",
                    f"other_{i}.txt",
                    content=bytes([65 + (i % 26)]) * (2000 + i * 250),
                )
            )
            files.append(_SyntheticFile(f"gd_none_{i}", f"drive_{i}.bin", content=None, size=None))

        config = sim_mod.SimilarityConfig(
            threshold=0.95,
            methods=[
                sim_mod.SimilarityMethod.CONTENT_TEXT,
                sim_mod.SimilarityMethod.CONTENT_BINARY,
            ],
            enable_content_similarity=True,
        )
        detector = sim_mod.SimilarityDetector(config, cache_manager=_MemorySimilarityCache())
        self.addCleanup(detector.close)

        groups = detector.find_similar_files(files)
        group_sets = [{f.get_id() for f in grp} for grp in groups.values()]

        self.assertTrue(any({"t_999", "t_1001"}.issubset(g) for g in group_sets))
        self.assertTrue(any({"b_99kb", "b_101kb"}.issubset(g) for g in group_sets))

        # No file appears in multiple groups and None-content entries are never grouped together
        all_grouped_ids = [f.get_id() for grp in groups.values() for f in grp]
        self.assertEqual(len(all_grouped_ids), len(set(all_grouped_ids)))
        self.assertFalse(any(fid.startswith("gd_none_") for fid in all_grouped_ids))


if __name__ == "__main__":
    unittest.main()
