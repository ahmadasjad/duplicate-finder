"""Tests for SimilarityDetector._image_structural_similarity."""

import importlib
import math
import types
import unittest
from unittest.mock import patch

from tests._stubs import install_missing_dependency_stubs

install_missing_dependency_stubs()

sim_mod = importlib.import_module("app.similarity")


class _FakeMatrix:
    def __init__(self, rows):
        self._rows = rows

    def __getitem__(self, idx):
        row, col = idx
        return self._rows[row][col]


class _FakeArray:
    """Pure-Python 1D/2D array stand-in supporting shape, ndim, astype, /, and flatten."""

    def __init__(self, rows):
        self._data = rows
        if rows and isinstance(rows[0], list):
            self.ndim = 2
            self.shape = (len(rows), len(rows[0]))
        elif rows == []:
            self.ndim = 2
            self.shape = (0, 0)
        else:
            self.ndim = 1
            self.shape = (len(rows),)

    def astype(self, _dtype):
        if self.ndim == 2:
            return _FakeArray([[float(x) for x in row] for row in self._data])
        return _FakeArray([float(x) for x in self._data])

    def __truediv__(self, scalar):
        if self.ndim == 2:
            return _FakeArray([[x / scalar for x in row] for row in self._data])
        return _FakeArray([x / scalar for x in self._data])

    def flatten(self):
        if self.ndim == 2:
            return [x for row in self._data for x in row]
        return list(self._data)


class _ImgFile:
    def __init__(self, arr, is_img=True):
        self._arr = arr
        self._is_img = is_img

    def is_image_file(self):
        return self._is_img

    def get_image(self):
        return self._arr


class TestImageStructuralSimilarity(unittest.TestCase):
    """Verify normalized cross-correlation scaling, blank-image handling, and bounds."""

    def setUp(self):
        self.detector = sim_mod.SimilarityDetector.__new__(sim_mod.SimilarityDetector)
        self.detector.config = sim_mod.SimilarityConfig()
        self.resize_calls = []

        def _fake_resize(img, dsize, interpolation=None):
            width, height = dsize
            self.resize_calls.append((img.shape, (width, height), interpolation))
            return _FakeArray([[float((r * width + c) % 256) for c in range(width)] for r in range(height)])

        self.fake_cv2 = types.SimpleNamespace(INTER_AREA=3, resize=_fake_resize)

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

        self.fake_np = types.SimpleNamespace(
            float64=float,
            std=_std,
            array_equal=lambda a, b: a == b,
            corrcoef=_corrcoef,
            isnan=math.isnan,
        )

    def _score(self, arr1, arr2):
        with (
            patch.object(sim_mod, "cv2", self.fake_cv2),
            patch.object(sim_mod, "np", self.fake_np),
        ):
            return self.detector._image_structural_similarity(_ImgFile(arr1), _ImgFile(arr2))

    def test_identical_textured_images_return_one_without_resize(self):
        tex = _FakeArray([[10, 50], [200, 100]])
        self.assertAlmostEqual(self._score(tex, tex), 1.0)
        self.assertEqual(self.resize_calls, [])

    def test_uncorrelated_and_inverted_images_clamp_to_zero(self):
        tex = _FakeArray([[10, 50], [200, 100]])
        inv = _FakeArray([[245, 205], [55, 155]])
        u1 = _FakeArray([[200, 0], [200, 0]])
        u2 = _FakeArray([[200, 200], [0, 0]])

        self.assertEqual(self._score(tex, inv), 0.0)
        self.assertEqual(self._score(u1, u2), 0.0)

    def test_moderate_correlation_is_not_inflated_above_threshold(self):
        c1 = _FakeArray([[0, 0, 0, 255], [0, 0, 0, 0]])
        c2 = _FakeArray([[0, 0, 255, 255], [0, 0, 0, 0]])
        score = self._score(c1, c2)
        self.assertAlmostEqual(score, math.sqrt(3 / 7))
        self.assertLess(score, 0.70)

    def test_blank_constant_image_handling(self):
        black = _FakeArray([[0, 0], [0, 0]])
        white = _FakeArray([[255, 255], [255, 255]])
        tex = _FakeArray([[10, 50], [200, 100]])

        self.assertEqual(self._score(black, black), 1.0)
        self.assertEqual(self._score(black, white), 0.0)
        self.assertEqual(self._score(black, tex), 0.0)

    def test_zero_dimension_and_1d_arrays_guard_against_cv2_resize(self):
        tex = _FakeArray([[10, 50], [200, 100]])
        self.assertEqual(self._score(_FakeArray([[], []]), tex), 0.0)
        self.assertEqual(self._score(_FakeArray([1, 2, 3]), tex), 0.0)
        self.assertEqual(self.resize_calls, [])

    def test_oversized_images_cap_resize_dimensions_to_512(self):
        big = types.SimpleNamespace(ndim=2, shape=(3000, 4000))
        self.assertAlmostEqual(self._score(big, big), 1.0)
        self.assertEqual(
            self.resize_calls,
            [((3000, 4000), (512, 512), 3), ((3000, 4000), (512, 512), 3)],
        )


if __name__ == "__main__":
    unittest.main()
