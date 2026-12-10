"""Tests for bounded get_content(), vectorized binary similarity, and bounded text similarity."""

import difflib
import importlib
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

local_mod = importlib.import_module("app.storage_providers.local_filesystem")
gd_mod = importlib.import_module("app.storage_providers.google_drive.provider")
sim_mod = importlib.import_module("app.similarity")


class _StubCacheManager:
    """In-memory similarity cache stub keeping SQLite untouched in unit tests."""

    def __init__(self):
        self.rows = {}

    def get_similarity_score(self, *_args, **_kwargs):
        return None

    def cache_similarity_score(self, *_args, **_kwargs):
        pass

    def close(self):
        pass


class _ContentFile(dict):
    """Test file double recording get_content calls and optional 0-arg legacy behavior."""

    def __init__(self, file_id: str, name: str, payload: Optional[bytes], *, size: Optional[int] = None, accept_max_bytes: bool = True):
        data = {"id": file_id, "name": name}
        if size is not None:
            data["size"] = size
        super().__init__(data)
        self._payload = payload
        self._accept_max_bytes = accept_max_bytes
        self.get_content_calls = []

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

    def is_text_file(self) -> bool:
        return self.get_extension() in {".txt", ".md", ".py", ".log"}

    def is_image_file(self) -> bool:
        return False

    def get_content(self, *args, **kwargs):
        if not self._accept_max_bytes and (args or kwargs):
            raise TypeError("legacy 0-arg get_content()")
        max_bytes = kwargs.get("max_bytes", args[0] if args else None)
        self.get_content_calls.append(max_bytes)
        if self._payload is None:
            return None
        if max_bytes is None:
            return self._payload
        return self._payload[:max_bytes]


class TestContentSimilarityBounds(unittest.TestCase):
    """Verify bounded reads, vectorized binary comparison, and bounded SequenceMatcher."""

    def _make_detector(self, threshold: float = 0.8):
        config = sim_mod.SimilarityConfig(
            threshold=threshold,
            methods=[
                sim_mod.SimilarityMethod.CONTENT_TEXT,
                sim_mod.SimilarityMethod.CONTENT_BINARY,
            ],
        )
        detector = sim_mod.SimilarityDetector(config, cache_manager=_StubCacheManager())
        self.addCleanup(detector.close)
        return detector

    def test_local_and_gdrive_get_content_respect_max_bytes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "blob.bin"
            raw = b"0123456789" * 20  # 200 bytes
            path.write_bytes(raw)

            lf = local_mod.LocalFile({"path": str(path), "id": str(path)})
            self.assertEqual(lf.get_content(max_bytes=10), b"0123456789")
            self.assertEqual(lf.get_content(max_bytes=0), b"")
            self.assertEqual(lf.get_content(max_bytes=None), raw)

            with patch.object(local_mod.LocalFile.get_content, "__defaults__", (32,)):
                self.assertEqual(lf.get_content(), raw[:32])

            gf = gd_mod.GoogleDriveFile(drive=None, id="g1", name="g.bin", content=raw)
            self.assertEqual(gf.get_content(max_bytes=12), raw[:12])
            self.assertEqual(gf.get_content(max_bytes=0), b"")
            self.assertEqual(gf.get_content(max_bytes=None), raw)

            gf_empty = gd_mod.GoogleDriveFile(drive=None, id="g2", name="missing.bin")
            self.assertIsNone(gf_empty.get_content(max_bytes=12))

    def test_binary_similarity_exact_and_size_mismatch_early_exit(self):
        detector = self._make_detector(threshold=0.8)

        # Identical small binary files
        a = _ContentFile("b1", "a.bin", b"ABCDEFGH", size=8)
        b = _ContentFile("b2", "b.bin", b"ABCDEFGH", size=8)
        self.assertEqual(detector._binary_content_similarity(a, b), 1.0)

        # Partial difference & unequal small sizes match byte-overlap formula
        c = _ContentFile("b3", "c.bin", b"ABCDXXXX", size=8)
        d = _ContentFile("b4", "d.bin", b"ABCD", size=4)
        self.assertAlmostEqual(detector._binary_content_similarity(c, d), 4 / 8)

        # Empty files return 1.0, missing/None content returns 0.0 (not 1.0!)
        empty1 = _ContentFile("e1", "e1.bin", b"", size=0)
        empty2 = _ContentFile("e2", "e2.bin", b"", size=0)
        none1 = _ContentFile("n1", "n1.bin", None)
        none2 = _ContentFile("n2", "n2.bin", None)
        self.assertEqual(detector._binary_content_similarity(empty1, empty2), 1.0)
        self.assertEqual(detector._binary_content_similarity(none1, none2), 0.0)

        # Oversized files with incompatible sizes early-exit without reading content
        huge = _ContentFile("h1", "huge.iso", b"Z" * 100, size=500 * 1024 * 1024)
        small_large = _ContentFile("h2", "tiny.bin", b"Z" * 100, size=2 * 1024 * 1024)
        self.assertEqual(detector._binary_content_similarity(huge, small_large), 0.0)
        self.assertEqual(huge.get_content_calls, [])
        self.assertEqual(small_large.get_content_calls, [])

        # Compatible large files (size ratio >= threshold) read at most _MAX_BINARY_COMPARE_BYTES and scale by size ratio
        prefix = b"X" * detector._MAX_BINARY_COMPARE_BYTES
        large1 = _ContentFile("l1", "l1.bin", prefix + b"TAIL1", size=10 * 1024 * 1024)
        large2 = _ContentFile("l2", "l2.bin", prefix + b"TAIL2", size=12 * 1024 * 1024)
        score = detector._binary_content_similarity(large1, large2)
        self.assertAlmostEqual(score, 10 / 12, places=6)
        self.assertEqual(large1.get_content_calls, [detector._MAX_BINARY_COMPARE_BYTES])
        self.assertEqual(large2.get_content_calls, [detector._MAX_BINARY_COMPARE_BYTES])

    def test_text_similarity_bounds_large_texts_and_caches_reads(self):
        detector = self._make_detector(threshold=0.8)

        # Small text matches difflib.SequenceMatcher directly and respects legacy 0-arg subclass
        t1 = _ContentFile("t1", "a.txt", b"hello world\nline two\n", accept_max_bytes=False)
        t2 = _ContentFile("t2", "b.txt", b"hello world\nline 2\n")
        expected = difflib.SequenceMatcher(
            None, "hello world\nline two\n", "hello world\nline 2\n"
        ).ratio()
        self.assertAlmostEqual(detector._text_content_similarity(t1, t2), expected)
        # Repeat comparison hits LRU cache instead of re-reading
        self.assertAlmostEqual(detector._text_content_similarity(t1, t2), expected)
        self.assertEqual(len(t1.get_content_calls), 1)
        self.assertEqual(t2.get_content_calls, [detector._MAX_TEXT_COMPARE_BYTES])

        # Multi-line large text (> _MAX_DIFFLIB_CHARS) uses bounded line comparison without hanging
        line_block = "\n".join(f"log entry number {i:05d} payload abcdef" for i in range(2500)).encode("utf-8")
        self.assertGreater(len(line_block), detector._MAX_DIFFLIB_CHARS)
        big1 = _ContentFile("bt1", "log1.txt", line_block, size=len(line_block))
        big2 = _ContentFile("bt2", "log2.txt", line_block.replace(b"00001", b"99999"), size=len(line_block))
        sim_multiline = detector._text_content_similarity(big1, big2)
        self.assertGreater(sim_multiline, 0.99)

        # Single giant line (> _MAX_DIFFLIB_CHARS) slices prefix safely
        giant = (b"A" * (detector._MAX_DIFFLIB_CHARS + 20_000))
        g1 = _ContentFile("s1", "min1.txt", giant, size=len(giant))
        g2 = _ContentFile("s2", "min2.txt", giant, size=len(giant))
        self.assertEqual(detector._text_content_similarity(g1, g2), 1.0)


if __name__ == "__main__":
    unittest.main()
