"""Module for similarity-based duplicate detection."""

import os
from collections import Counter, OrderedDict
import hashlib
import json
import logging
from typing import Dict, List, Tuple, Optional, Set
from dataclasses import dataclass
from enum import Enum
import difflib
from io import BytesIO

import cv2
import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)


class SimilarityMethod(Enum):
    """Available similarity detection methods."""
    HASH_EXACT = "hash_exact"
    HASH_PERCEPTUAL = "hash_perceptual"
    CONTENT_TEXT = "content_text"
    CONTENT_BINARY = "content_binary"
    IMAGE_STRUCTURAL = "image_structural"
    FILENAME_FUZZY = "filename_fuzzy"


@dataclass
class SimilarityConfig:
    """Configuration for similarity detection."""
    threshold: float = 1.0  # 1.0 = 100% (exact), 0.95 = 95%, etc.
    methods: List[SimilarityMethod] = None
    enable_perceptual_hash: bool = True
    enable_content_similarity: bool = True
    enable_image_similarity: bool = True
    enable_filename_similarity: bool = False

    def __post_init__(self):
        if self.methods is None:
            if not (
                self.enable_perceptual_hash
                or self.enable_content_similarity
                or self.enable_image_similarity
                or self.enable_filename_similarity
            ):
                self.methods = [
                    SimilarityMethod.HASH_EXACT,
                    SimilarityMethod.HASH_PERCEPTUAL,
                    SimilarityMethod.CONTENT_TEXT,
                    SimilarityMethod.IMAGE_STRUCTURAL,
                ]
                self.enable_perceptual_hash = True
                self.enable_content_similarity = True
                self.enable_image_similarity = True
            else:
                methods = [SimilarityMethod.HASH_EXACT]
                if self.enable_perceptual_hash:
                    methods.append(SimilarityMethod.HASH_PERCEPTUAL)
                if self.enable_content_similarity:
                    methods.append(SimilarityMethod.CONTENT_TEXT)
                    methods.append(SimilarityMethod.CONTENT_BINARY)
                if self.enable_image_similarity:
                    methods.append(SimilarityMethod.IMAGE_STRUCTURAL)
                if self.enable_filename_similarity:
                    methods.append(SimilarityMethod.FILENAME_FUZZY)
                self.methods = methods


class SimilarityDetector:
    """Detects similar files using various algorithms."""

    _MAX_TEXT_COMPARE_BYTES = 512 * 1024
    _MAX_BINARY_COMPARE_BYTES = 1024 * 1024
    _MAX_DIFFLIB_CHARS = 50_000
    _MAX_DIFFLIB_LINES = 5_000

    def __init__(self, config: SimilarityConfig, cache_manager=None):
        self.config = config
        self._image_extensions = {'.jpg', '.jpeg', '.png', '.bmp', '.gif', '.tiff', '.webp'}
        self._text_extensions = {'.txt', '.md', '.py', '.js', '.html', '.css', '.json', '.xml', '.csv'}

        if cache_manager is not None:
            self.cache_manager = cache_manager
        else:
            from app.storage_providers.google_drive.cache_manager import DriveCache
            self.cache_manager = DriveCache()

        # Performance optimization: Cache feature vectors and per-file decoded/content artifacts
        self._feature_cache = {}
        self._file_hash_cache: Optional[Dict[str, Optional[str]]] = None
        self._perceptual_hash_cache: Dict[str, Optional[int]] = {}
        self._structural_image_cache: "OrderedDict[str, Optional[np.ndarray]]" = OrderedDict()
        self._structural_cache_max_entries = 128
        self._content_cache: "OrderedDict[Tuple[str, int], Optional[bytes]]" = OrderedDict()
        self._content_cache_max_entries = 64
        self._optimization_threshold = 100  # Use optimized algorithm for large file sets

    def close(self) -> None:
        """Release underlying cache manager resources."""
        if hasattr(self, "cache_manager") and self.cache_manager is not None:
            self.cache_manager.close()

    def find_similar_files(self, files: List[dict], update_progress=None) -> Dict[str, List[dict]]:
        """
        Find similar files using configured similarity methods.

        Args:
            files: List of file dictionaries with 'path' key
            update_progress: Optional callback function to report progress

        Returns:
            Dictionary mapping similarity group ID to list of similar files
        """
        import time
        start_time = time.time()

        logger.info("Starting similarity detection with %d files", len(files))
        logger.debug("Similarity configuration: %s", self.config)

        if self.config.threshold >= 1.0:
            # Use exact hash for 100% similarity
            result = self._find_exact_duplicates(files)
            elapsed = time.time() - start_time
            logger.info("Exact duplicate detection completed in %.2f seconds", elapsed)
            return result

        # Clear per-run caches for new detection run
        self._feature_cache.clear()
        self._file_hash_cache = {}

        try:
            # Use optimized algorithm for large file sets
            if len(files) > self._optimization_threshold:
                logger.info("Using optimized similarity detection for %d files", len(files))
                result = self._find_similar_files_optimized(files, update_progress=update_progress)
            else:
                logger.info("Using standard similarity detection for %d files", len(files))
                result = self._find_similar_files_standard(files, update_progress=update_progress)
        finally:
            self._file_hash_cache = None

        elapsed = time.time() - start_time
        total_groups = len(result)
        total_files = sum(len(group) for group in result.values())
        logger.info("Similarity detection completed in %.2f seconds: %d groups, %d files",
                   elapsed, total_groups, total_files)

        # Final progress update
        if update_progress:
            update_progress(1.0, f"Completed! Found {total_groups} groups with {total_files} similar files")

        return result

    def _find_similar_files_standard(self, files: List[dict], update_progress=None) -> Dict[str, List[dict]]:
        """Standard O(n²) similarity detection for small file sets."""
        import time
        start_time = time.time()

        similar_groups = {}
        processed_files = set()
        group_index = 1
        comparisons_made = 0
        total_files = len(files)

        for i, file1 in enumerate(files):
            if file1.get_id() in processed_files:
                continue

            # Start a new similarity group
            similar_files = [file1]
            processed_files.add(file1.get_id())

            # Compare with remaining files
            for file2 in files[i+1:]:
                if file2.get_id() in processed_files:
                    continue

                similarity_score = self.get_similarity_score(file1, file2)
                comparisons_made += 1
                if similarity_score >= self.config.threshold:
                    similar_files.append(file2)
                    processed_files.add(file2.get_id())

            # Only keep groups with more than one file
            if len(similar_files) > 1:
                similar_groups[f"group_{group_index}"] = similar_files
                group_index += 1

            # Report progress
            if update_progress and i % 10 == 0:  # Report every 10 files to avoid too many updates
                progress = (i + 1) / total_files
                update_progress(progress, f"Processing file {i+1}/{total_files} - Found {len(similar_groups)} groups")

        elapsed = time.time() - start_time
        logger.debug("Standard detection: %d comparisons in %.3f seconds", comparisons_made, elapsed)

        return similar_groups

    @staticmethod
    def _bit_count(value: int) -> int:
        """Count set bits in an integer across Python 3.8+ versions."""
        if hasattr(value, "bit_count"):
            return value.bit_count()
        return bin(value).count("1")

    @staticmethod
    def _add_candidate_pair(candidates: Dict[int, Set[int]], idx1: int, idx2: int) -> None:
        """Register an undirected candidate pair (min_idx, max_idx)."""
        if idx1 == idx2:
            return
        low, high = (idx1, idx2) if idx1 < idx2 else (idx2, idx1)
        bucket = candidates.get(low)
        if bucket is None:
            candidates[low] = {high}
        else:
            bucket.add(high)

    def _get_cached_file_hash(self, file_obj) -> Optional[str]:
        """Return file hash, caching once per file during a similarity scan."""
        file_id = file_obj.get_id() if hasattr(file_obj, "get_id") else None
        cache = getattr(self, "_file_hash_cache", None)
        if cache is not None and file_id is not None and file_id in cache:
            return cache[file_id]

        file_hash = file_obj.get_file_hash() if hasattr(file_obj, "get_file_hash") else None
        if cache is not None and file_id is not None:
            cache[file_id] = file_hash
        return file_hash

    def _add_exact_hash_candidates(
        self,
        files: List[dict],
        candidates: Dict[int, Set[int]],
    ) -> None:
        """Generate candidate pairs sharing an identical file hash in O(n)."""
        by_hash: Dict[str, List[int]] = {}
        for idx, file_obj in enumerate(files):
            file_hash = self._get_cached_file_hash(file_obj)
            if file_hash:
                by_hash.setdefault(str(file_hash), []).append(idx)

        for indices in by_hash.values():
            if len(indices) < 2:
                continue
            for pos, idx1 in enumerate(indices):
                for idx2 in indices[pos + 1:]:
                    self._add_candidate_pair(candidates, idx1, idx2)

    def _add_perceptual_image_candidates(
        self,
        files: List[dict],
        image_indices: List[int],
        candidates: Dict[int, Set[int]],
        threshold: float,
    ) -> None:
        """Generate perceptual-hash candidate pairs without brittle top-row bit cliffs."""
        hashed: List[Tuple[int, int]] = []
        for idx in image_indices:
            phash = self._calculate_perceptual_hash(files[idx])
            if phash is not None:
                hashed.append((idx, phash))

        if len(hashed) < 2:
            return

        max_bits = int((1.0 - threshold) * 64 + 1e-9)
        if max_bits <= 15:
            # Pigeonhole Principle: any pair differing in <= 15 of 64 bits
            # must share at least one of 16 disjoint 4-bit bands.
            band_buckets: Dict[Tuple[int, int], List[Tuple[int, int]]] = {}
            for idx, phash in hashed:
                for band_idx in range(16):
                    nibble = (phash >> (band_idx * 4)) & 0xF
                    band_buckets.setdefault((band_idx, nibble), []).append((idx, phash))

            seen_pairs: Set[Tuple[int, int]] = set()
            for bucket in band_buckets.values():
                if len(bucket) < 2:
                    continue
                for pos, (idx1, hash1) in enumerate(bucket):
                    for idx2, hash2 in bucket[pos + 1:]:
                        pair = (idx1, idx2) if idx1 < idx2 else (idx2, idx1)
                        if pair in seen_pairs:
                            continue
                        seen_pairs.add(pair)
                        if (1.0 - self._bit_count(hash1 ^ hash2) / 64.0) >= threshold:
                            self._add_candidate_pair(candidates, idx1, idx2)
        else:
            # Permissive threshold (< 0.765): compare precomputed integer hashes cleanly in O(k^2) ints.
            for pos, (idx1, hash1) in enumerate(hashed):
                for idx2, hash2 in hashed[pos + 1:]:
                    if (1.0 - self._bit_count(hash1 ^ hash2) / 64.0) >= threshold:
                        self._add_candidate_pair(candidates, idx1, idx2)

    def _add_structural_image_candidates(
        self,
        files: List[dict],
        image_indices: List[int],
        candidates: Dict[int, Set[int]],
        threshold: float,
    ) -> None:
        """Generate structural-image candidates using 16x16 normalized signatures."""
        sig_indices: List[int] = []
        sig_vectors: List[np.ndarray] = []
        constant_entries: List[Tuple[int, float]] = []
        fallback_indices: List[int] = []

        for idx in image_indices:
            try:
                img = self._get_bounded_image(files[idx])
            except Exception:
                continue
            if img is None or getattr(img, "ndim", 0) < 2 or img.shape[0] <= 0 or img.shape[1] <= 0:
                continue

            try:
                img_arr = np.asarray(img, dtype=np.float32)
                img_std = float(np.std(img_arr))
                if img_std == 0.0:
                    constant_entries.append((idx, float(np.mean(img_arr))))
                    continue

                small = cv2.resize(img, (16, 16), interpolation=cv2.INTER_AREA)
                if getattr(small, "shape", ())[:2] != (16, 16):
                    fallback_indices.append(idx)
                    continue

                small_flat = np.asarray(small, dtype=np.float32).reshape(-1)
                centered = small_flat - float(np.mean(small_flat))
                norm = float(np.linalg.norm(centered))
                if norm <= 1e-6:
                    # High-frequency texture averaged out in 16x16; keep recall via fallback.
                    fallback_indices.append(idx)
                    continue

                sig_indices.append(idx)
                sig_vectors.append(centered / norm)
            except Exception:
                fallback_indices.append(idx)

        for pos, (idx1, val1) in enumerate(constant_entries):
            for idx2, val2 in constant_entries[pos + 1:]:
                if abs(val1 - val2) <= 1e-3:
                    self._add_candidate_pair(candidates, idx1, idx2)

        if len(sig_vectors) >= 2:
            coarse_floor = min(threshold, max(0.25, threshold - 0.35)) if threshold > 0.0 else 0.0
            mat = np.vstack(sig_vectors)
            chunk_size = 256
            total_sigs = len(sig_indices)
            for start in range(0, total_sigs, chunk_size):
                end = min(start + chunk_size, total_sigs)
                scores = mat[start:end] @ mat.T
                for row_offset in range(end - start):
                    i_pos = start + row_offset
                    idx1 = sig_indices[i_pos]
                    matching_cols = np.flatnonzero(scores[row_offset, i_pos + 1:] >= coarse_floor) + (i_pos + 1)
                    for j_pos in matching_cols:
                        self._add_candidate_pair(candidates, idx1, sig_indices[int(j_pos)])

        if fallback_indices:
            textured_indices = sig_indices + fallback_indices
            for idx1 in fallback_indices:
                for idx2 in textured_indices:
                    self._add_candidate_pair(candidates, idx1, idx2)

    def _add_image_candidates(
        self,
        files: List[dict],
        candidates: Dict[int, Set[int]],
        active_methods: Set[SimilarityMethod],
    ) -> None:
        """Generate image candidate pairs independently for enabled perceptual/structural methods."""
        image_indices = [idx for idx, f in enumerate(files) if f.is_image_file()]
        if len(image_indices) < 2:
            return

        threshold = max(0.0, min(1.0, float(self.config.threshold)))
        perceptual_enabled = SimilarityMethod.HASH_PERCEPTUAL in active_methods
        structural_enabled = SimilarityMethod.IMAGE_STRUCTURAL in active_methods

        # For moderate image counts inside a large mixed directory, compare all image pairs.
        if len(image_indices) <= self._optimization_threshold and (
            structural_enabled or threshold < 0.765
        ):
            for pos, idx1 in enumerate(image_indices):
                for idx2 in image_indices[pos + 1:]:
                    self._add_candidate_pair(candidates, idx1, idx2)
            return

        if perceptual_enabled:
            self._add_perceptual_image_candidates(files, image_indices, candidates, threshold)

        if structural_enabled:
            self._add_structural_image_candidates(files, image_indices, candidates, threshold)

    def _add_size_window_candidates(
        self,
        files: List[dict],
        candidates: Dict[int, Set[int]],
        *,
        text_only: bool,
    ) -> None:
        """Generate size-compatible content pairs via sliding window with no hard bin cliffs."""
        sized_entries: List[Tuple[int, int]] = []
        max_bytes = self._MAX_TEXT_COMPARE_BYTES if text_only else self._MAX_BINARY_COMPARE_BYTES

        for idx, file_obj in enumerate(files):
            if text_only and not file_obj.is_text_file():
                continue
            if not text_only and (file_obj.is_image_file() or file_obj.is_text_file()):
                continue

            size = self._get_file_size(file_obj)
            if size is None:
                content = self._read_bounded_content(file_obj, max_bytes)
                if content is None:
                    # Unreadable/remote file without content cannot match on content similarity.
                    continue
                size = len(content)

            sized_entries.append((size, idx))

        if len(sized_entries) < 2:
            return

        sized_entries.sort(key=lambda item: (item[0], item[1]))
        threshold = max(0.0, min(1.0, float(self.config.threshold)))

        for a_pos, (size1, idx1) in enumerate(sized_entries):
            for size2, idx2 in sized_entries[a_pos + 1:]:
                if size1 == 0 and size2 == 0:
                    self._add_candidate_pair(candidates, idx1, idx2)
                    continue
                if size1 == 0:
                    # Later sizes are >= size2 > 0, so zero vs non-zero can never match.
                    break
                if text_only:
                    # Conservative UTF-8 upper bound (at most 4 bytes per character).
                    upper_bound = (2.0 * size1) / (size1 + size2 / 4.0)
                else:
                    upper_bound = size1 / size2
                if upper_bound < threshold:
                    break
                self._add_candidate_pair(candidates, idx1, idx2)

    def _add_filename_candidates(
        self,
        files: List[dict],
        candidates: Dict[int, Set[int]],
    ) -> None:
        """Generate cross-extension filename pairs pruned by exact length and character bounds."""
        entries: List[Tuple[int, Counter, int]] = []
        empty_indices: List[int] = []

        for idx, file_obj in enumerate(files):
            stem = file_obj.get_name(with_extension=False).lower()
            if not stem:
                empty_indices.append(idx)
            else:
                entries.append((len(stem), Counter(stem), idx))

        for pos, idx1 in enumerate(empty_indices):
            for idx2 in empty_indices[pos + 1:]:
                self._add_candidate_pair(candidates, idx1, idx2)

        if len(entries) < 2:
            return

        entries.sort(key=lambda item: (item[0], item[2]))
        threshold = max(0.0, min(1.0, float(self.config.threshold)))

        for a_pos, (len1, counts1, idx1) in enumerate(entries):
            for len2, counts2, idx2 in entries[a_pos + 1:]:
                if (2.0 * len1) / (len1 + len2) < threshold:
                    break
                common_chars = sum(min(cnt, counts2.get(ch, 0)) for ch, cnt in counts1.items())
                if (2.0 * common_chars) / (len1 + len2) >= threshold:
                    self._add_candidate_pair(candidates, idx1, idx2)

    def _find_similar_files_optimized(self, files: List[dict], update_progress=None) -> Dict[str, List[dict]]:
        """
        Optimized similarity detection using method-aware candidate generation.
        Prunes incompatible pairs without dropping cross-extension matches,
        single-bit perceptual hash variations, or size-boundary pairs.
        """
        logger.info("Starting optimized similarity detection")

        active_methods = set(self._get_ordered_methods())
        if not active_methods:
            return {}

        candidates: Dict[int, Set[int]] = {}
        total_files = len(files)

        if update_progress:
            update_progress(0.1, f"Indexing {total_files} files for similarity candidates...")

        if SimilarityMethod.HASH_EXACT in active_methods:
            self._add_exact_hash_candidates(files, candidates)

        if (
            SimilarityMethod.HASH_PERCEPTUAL in active_methods
            or SimilarityMethod.IMAGE_STRUCTURAL in active_methods
        ):
            self._add_image_candidates(files, candidates, active_methods)

        if SimilarityMethod.CONTENT_TEXT in active_methods:
            self._add_size_window_candidates(files, candidates, text_only=True)

        if SimilarityMethod.CONTENT_BINARY in active_methods:
            self._add_size_window_candidates(files, candidates, text_only=False)

        if SimilarityMethod.FILENAME_FUZZY in active_methods:
            self._add_filename_candidates(files, candidates)

        similar_groups: Dict[str, List[dict]] = {}
        processed_indices: Set[int] = set()
        group_index = 1

        for i, file1 in enumerate(files):
            if i in processed_indices:
                continue

            neighbor_indices = candidates.get(i)
            if not neighbor_indices:
                continue

            similar_files = [file1]
            processed_indices.add(i)

            for j in sorted(neighbor_indices):
                if j in processed_indices:
                    continue

                file2 = files[j]
                similarity_score = self.get_similarity_score(file1, file2)
                if similarity_score >= self.config.threshold:
                    similar_files.append(file2)
                    processed_indices.add(j)

            if len(similar_files) > 1:
                similar_groups[f"group_{group_index}"] = similar_files
                group_index += 1

            if update_progress and (i % 10 == 0 or i == total_files - 1):
                progress = 0.2 + 0.8 * ((i + 1) / max(total_files, 1))
                update_progress(
                    min(1.0, progress),
                    f"Evaluating candidates {i + 1}/{total_files} - Found {len(similar_groups)} groups",
                )

        return similar_groups

    def _get_cache_config_key(self) -> str:
        """Return a stable cache key capturing active threshold and enabled similarity methods."""
        payload = {
            "threshold": round(float(self.config.threshold), 6),
            "methods": sorted(method.value for method in self._get_ordered_methods()),
        }
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]

    @staticmethod
    def _get_file_fingerprint(file_obj) -> str:
        """Build a lightweight version fingerprint so edited files invalidate cached scores."""
        if isinstance(file_obj, dict):
            path = file_obj.get("path")
            if isinstance(path, str) and path:
                try:
                    stat = os.stat(path)
                    return f"local:{stat.st_size}:{stat.st_mtime_ns}"
                except OSError:
                    pass

            size = file_obj.get("size")
            modified = file_obj.get("modifiedTime")
            md5 = file_obj.get("md5Checksum") or file_obj.get("md5_hash") or file_obj.get("md5")
            if any(v is not None and v != "" for v in (size, modified, md5)):
                return f"meta:{size}:{modified}:{md5}"

        file_hash = file_obj.get_file_hash() if hasattr(file_obj, "get_file_hash") else None
        return f"hash:{file_hash}" if file_hash else ""

    def get_similarity_score(self, file1: dict, file2: dict) -> float:
        """
        Get the cached similarity score between two files, if available.

        Returns:
            Float similarity score or 0.0 if not found
        """
        config_key = self._get_cache_config_key()
        fp1 = self._get_file_fingerprint(file1)
        fp2 = self._get_file_fingerprint(file2)

        existing_score = self.cache_manager.get_similarity_score(
            file1.get_id(),
            file2.get_id(),
            config_key=config_key,
            fingerprint_a=fp1,
            fingerprint_b=fp2,
        )
        if existing_score is not None:
            return float(existing_score)

        similarity_score = self._calculate_similarity(file1, file2)
        self.cache_manager.cache_similarity_score(
            file1.get_id(),
            file2.get_id(),
            similarity_score,
            config_key=config_key,
            fingerprint_a=fp1,
            fingerprint_b=fp2,
        )

        return similarity_score

    def _find_exact_duplicates(self, files: List[dict]) -> Dict[str, List[dict]]:
        """Find exact duplicates using MD5 hash."""
        file_dict = {}

        for file in files:
            file_hash = file.get_file_hash()
            if file_hash:
                if file_hash not in file_dict:
                    file_dict[file_hash] = []
                file_dict[file_hash].append(file)

        return {k: v for k, v in file_dict.items() if len(v) > 1}

    def _calculate_similarity(self, file1: dict, file2: dict) -> float:
        """
        Calculate similarity score between two files.

        Returns:
            Float between 0.0 and 1.0 representing similarity
        """
        import time
        start_time = time.time()

        # Quick check: if files have same hash, they're identical
        if self._files_have_same_hash(file1, file2):
            logger.debug(f"Files identical by hash: {file1.get_id()} == {file2.get_id()}")
            return 1.0

        max_similarity = 0.0
        remaining_methods = self.config.methods.copy()

        # Try methods in order of computational efficiency
        for method in self._get_ordered_methods():
            if method not in remaining_methods:
                continue

            try:
                similarity = self._calculate_method_similarity(method, file1, file2)
                max_similarity = max(max_similarity, similarity)

                # Early exit if we found high similarity
                if max_similarity >= self.config.threshold:
                    logger.debug(f"Early exit at {method.value}: {max_similarity:.3f}")
                    break

                # Remove method from remaining list
                remaining_methods.remove(method)

            except Exception as e:
                logger.debug(f"Error calculating {method.value} similarity: {e}")
                remaining_methods.remove(method)
                continue

        elapsed = time.time() - start_time
        if elapsed > 0.1:  # Log slow comparisons
            logger.debug(f"Similarity calculation took {elapsed:.3f}s for {file1.get_id()} vs {file2.get_id()}")

        return max_similarity

    def _get_ordered_methods(self) -> List[SimilarityMethod]:
        """Return methods ordered by computational efficiency (fastest first)."""
        ordered_methods = [
            SimilarityMethod.FILENAME_FUZZY,      # Fast: string comparison
            SimilarityMethod.HASH_EXACT,          # Fast: hash comparison
            SimilarityMethod.HASH_PERCEPTUAL,     # Medium: image processing
            SimilarityMethod.CONTENT_TEXT,        # Medium: text processing
            SimilarityMethod.CONTENT_BINARY,      # Slow: binary comparison
            SimilarityMethod.IMAGE_STRUCTURAL,    # Slow: image processing
        ]

        # Filter to only include enabled methods
        return [m for m in ordered_methods if self._is_method_enabled(m)]

    def _is_method_enabled(self, method: SimilarityMethod) -> bool:
        """Check if a similarity method is enabled in the configuration."""
        if method not in self.config.methods:
            return False

        if method == SimilarityMethod.HASH_PERCEPTUAL:
            return self.config.enable_perceptual_hash
        elif method == SimilarityMethod.CONTENT_TEXT or method == SimilarityMethod.CONTENT_BINARY:
            return self.config.enable_content_similarity
        elif method == SimilarityMethod.IMAGE_STRUCTURAL:
            return self.config.enable_image_similarity
        elif method == SimilarityMethod.FILENAME_FUZZY:
            return self.config.enable_filename_similarity
        else:
            return True

    def _calculate_method_similarity(self, method: SimilarityMethod, file1: dict, file2: dict) -> float:
        """Calculate similarity using a specific method with caching."""
        cache_key = f"{method.value}_{file1.get_id()}_{file2.get_id()}"

        if cache_key in self._feature_cache:
            return self._feature_cache[cache_key]

        similarity = 0.0
        if method == SimilarityMethod.HASH_PERCEPTUAL and self.config.enable_perceptual_hash:
            similarity = self._perceptual_hash_similarity(file1, file2)
        elif method == SimilarityMethod.CONTENT_TEXT and self.config.enable_content_similarity:
            similarity = self._text_content_similarity(file1, file2)
        elif method == SimilarityMethod.CONTENT_BINARY and self.config.enable_content_similarity:
            similarity = self._binary_content_similarity(file1, file2)
        elif method == SimilarityMethod.IMAGE_STRUCTURAL and self.config.enable_image_similarity:
            similarity = self._image_structural_similarity(file1, file2)
        elif method == SimilarityMethod.FILENAME_FUZZY and self.config.enable_filename_similarity:
            similarity = self._filename_similarity(file1, file2)
        elif method == SimilarityMethod.HASH_EXACT:
            similarity = 1.0 if self._files_have_same_hash(file1, file2) else 0.0

        self._feature_cache[cache_key] = similarity
        return similarity

    def _files_have_same_hash(self, file1: dict, file2: dict) -> bool:
        """Check if two files have the same MD5 hash."""
        hash1 = self._get_cached_file_hash(file1)
        hash2 = self._get_cached_file_hash(file2)
        return bool(hash1 and hash2 and hash1 == hash2)

    def _perceptual_hash_similarity(self, file1: dict, file2: dict) -> float:
        """Calculate similarity using perceptual hashing for images."""

        if not file1.is_image_file() or not file2.is_image_file():
            return 0.0

        try:
            hash1 = self._calculate_perceptual_hash(file1)
            hash2 = self._calculate_perceptual_hash(file2)

            if hash1 is None or hash2 is None:
                return 0.0

            # Calculate Hamming distance
            hamming_distance = bin(hash1 ^ hash2).count('1')
            # Convert to similarity (0-1 scale)
            similarity = 1.0 - (hamming_distance / 64.0)  # 64 bits in hash
            return max(0.0, similarity)

        except Exception as e:
            logger.debug(f"Error calculating perceptual hash similarity: {e}")
            return 0.0

    def _calculate_perceptual_hash(self, image_file: dict) -> Optional[int]:
        """Calculate perceptual hash of an image, caching once per file."""
        cache = getattr(self, "_perceptual_hash_cache", None)
        file_id = image_file.get_id() if hasattr(image_file, "get_id") else None
        if cache is not None and file_id is not None and file_id in cache:
            return cache[file_id]

        image_path = image_file.get_path()
        try:
            img = image_file.get_image()
            if img is None:
                if cache is not None and file_id is not None:
                    cache[file_id] = None
                return None

            # Resize to 8x8
            img = cv2.resize(img, (8, 8))

            # Calculate average
            avg = img.mean()

            # Create hash
            hash_value = 0
            for i in range(8):
                for j in range(8):
                    if img[i, j] > avg:
                        hash_value |= (1 << (i * 8 + j))

            if cache is not None and file_id is not None:
                cache[file_id] = hash_value
            return hash_value

        except Exception as e:
            logger.debug(f"Error calculating perceptual hash for {image_path}: {e}")
            if cache is not None and file_id is not None:
                cache[file_id] = None
            return None

    @staticmethod
    def _get_file_size(file_obj) -> Optional[int]:
        """Return known byte size from metadata or filesystem without reading content."""
        if isinstance(file_obj, dict):
            raw_size = file_obj.get("size")
            if raw_size is not None:
                try:
                    parsed = int(raw_size)
                    if parsed >= 0:
                        return parsed
                except (TypeError, ValueError):
                    pass
            path = file_obj.get("path")
            if isinstance(path, str) and path:
                try:
                    return os.path.getsize(path)
                except OSError:
                    pass
        return None

    def _read_bounded_content(self, file_obj, max_bytes: int) -> Optional[bytes]:
        """Read up to max_bytes via file_obj.get_content with bounded LRU caching."""
        if max_bytes <= 0:
            return b""

        cache = getattr(self, "_content_cache", None)
        max_entries = getattr(self, "_content_cache_max_entries", 64)
        file_id = file_obj.get_id() if hasattr(file_obj, "get_id") else None
        cache_key = (file_id, max_bytes) if file_id is not None else None

        if cache is not None and cache_key is not None and cache_key in cache:
            cache.move_to_end(cache_key)
            return cache[cache_key]

        try:
            data = file_obj.get_content(max_bytes=max_bytes)
        except TypeError:
            data = file_obj.get_content()

        if data is not None and len(data) > max_bytes:
            data = data[:max_bytes]

        if cache is not None and cache_key is not None:
            self._store_structural_cache(cache, cache_key, data, max_entries)
        return data

    def _text_content_similarity(self, file1: dict, file2: dict) -> float:
        """Calculate bounded similarity for text files using difflib."""
        if not file1.is_text_file() or not file2.is_text_file():
            return 0.0

        try:
            max_bytes = self._MAX_TEXT_COMPARE_BYTES
            size1 = self._get_file_size(file1)
            size2 = self._get_file_size(file2)

            if size1 is not None and size2 is not None:
                if size1 == 0 and size2 == 0:
                    return 1.0
                if size1 == 0 or size2 == 0:
                    return 0.0
                max_known = max(size1, size2)
                min_known = min(size1, size2)
                length_upper_bound = (2.0 * min_known) / (size1 + size2)
                threshold = float(getattr(self.config, "threshold", 0.0))
                if max_known > max_bytes and length_upper_bound < threshold:
                    return 0.0

            bytes1 = self._read_bounded_content(file1, max_bytes)
            bytes2 = self._read_bounded_content(file2, max_bytes)
            if bytes1 is None or bytes2 is None:
                return 0.0

            content1 = bytes1.decode('utf-8', errors='ignore')
            content2 = bytes2.decode('utf-8', errors='ignore')
            if not content1 and not content2:
                return 1.0 if (size1 or 0) == 0 and (size2 or 0) == 0 else 0.0
            if not content1 or not content2:
                return 0.0

            if max(len(content1), len(content2)) <= self._MAX_DIFFLIB_CHARS:
                similarity = difflib.SequenceMatcher(None, content1, content2).ratio()
            else:
                lines1 = content1.splitlines()
                lines2 = content2.splitlines()
                if max(len(lines1), len(lines2)) > 1:
                    similarity = difflib.SequenceMatcher(
                        None,
                        lines1[:self._MAX_DIFFLIB_LINES],
                        lines2[:self._MAX_DIFFLIB_LINES],
                    ).ratio()
                else:
                    similarity = difflib.SequenceMatcher(
                        None,
                        content1[:self._MAX_DIFFLIB_CHARS],
                        content2[:self._MAX_DIFFLIB_CHARS],
                    ).ratio()

            if size1 is not None and size2 is not None and max(size1, size2) > max_bytes:
                similarity *= (2.0 * min(size1, size2)) / (size1 + size2)

            return float(similarity)

        except Exception as e:
            logger.debug(f"Error calculating text similarity: {e}")
            return 0.0

    def _binary_content_similarity(self, file1: dict, file2: dict) -> float:
        """Calculate bounded similarity for binary files using vectorized byte comparison."""
        if (
            file1.is_image_file()
            or file2.is_image_file()
            or file1.is_text_file()
            or file2.is_text_file()
        ):
            return 0.0

        try:
            max_compare = self._MAX_BINARY_COMPARE_BYTES
            size1 = self._get_file_size(file1)
            size2 = self._get_file_size(file2)

            if size1 is not None and size2 is not None:
                if size1 == 0 and size2 == 0:
                    return 1.0
                if size1 == 0 or size2 == 0:
                    return 0.0
                max_known = max(size1, size2)
                min_known = min(size1, size2)
                size_ratio = min_known / max_known
                threshold = float(getattr(self.config, "threshold", 0.0))
                if max_known > max_compare and size_ratio < threshold:
                    return 0.0

            content1 = self._read_bounded_content(file1, max_compare)
            content2 = self._read_bounded_content(file2, max_compare)
            if content1 is None or content2 is None:
                return 0.0
            if not content1 and not content2:
                return 1.0 if (size1 or 0) == 0 and (size2 or 0) == 0 else 0.0
            if not content1 or not content2:
                return 0.0

            common_sample = min(len(content1), len(content2))
            arr1 = np.frombuffer(content1, dtype=np.uint8, count=common_sample)
            arr2 = np.frombuffer(content2, dtype=np.uint8, count=common_sample)
            matches = int(np.count_nonzero(arr1 == arr2))

            if size1 is not None and size2 is not None and max(size1, size2) > max_compare:
                sample_ratio = matches / common_sample
                return float(sample_ratio * (min(size1, size2) / max(size1, size2)))

            max_len = max(len(content1), len(content2), size1 or 0, size2 or 0)
            if max_len == 0:
                return 1.0
            return float(matches / max_len)

        except Exception as e:
            logger.debug(f"Error calculating binary similarity: {e}")
            return 0.0

    def _get_bounded_image(self, image_file: dict, max_dim: int = 512):
        """Load image once per file, downsample to at most max_dim, and cache in bounded LRU."""
        cache = getattr(self, "_structural_image_cache", None)
        max_entries = getattr(self, "_structural_cache_max_entries", 128)
        file_id = image_file.get_id() if hasattr(image_file, "get_id") else None

        if cache is not None and file_id is not None and file_id in cache:
            cache.move_to_end(file_id)
            return cache[file_id]

        img = image_file.get_image()
        if img is None or img.ndim < 2 or img.shape[0] <= 0 or img.shape[1] <= 0:
            if cache is not None and file_id is not None:
                self._store_structural_cache(cache, file_id, None, max_entries)
            return None

        if img.shape[0] > max_dim or img.shape[1] > max_dim:
            bounded_h = min(img.shape[0], max_dim)
            bounded_w = min(img.shape[1], max_dim)
            img = cv2.resize(img, (bounded_w, bounded_h), interpolation=cv2.INTER_AREA)

        if cache is not None and file_id is not None:
            self._store_structural_cache(cache, file_id, img, max_entries)
        return img

    @staticmethod
    def _store_structural_cache(cache: OrderedDict, file_id: str, value, max_entries: int) -> None:
        """Store an entry in the structural image cache while enforcing max_entries LRU cap."""
        cache[file_id] = value
        cache.move_to_end(file_id)
        while len(cache) > max_entries:
            cache.popitem(last=False)

    def _image_structural_similarity(self, file1: dict, file2: dict) -> float:
        """Calculate structural similarity for images using normalized cross-correlation."""

        if not file1.is_image_file() or not file2.is_image_file():
            return 0.0

        max_dim = 512
        try:
            # Load bounded images (cached per file when get_id is available)
            img1 = self._get_bounded_image(file1, max_dim=max_dim)
            img2 = self._get_bounded_image(file2, max_dim=max_dim)

            if img1 is None or img2 is None or img1.ndim < 2 or img2.ndim < 2:
                return 0.0

            # Resize to shared bounded dimensions to cap float64 memory and prevent cv2 errors
            height = min(img1.shape[0], img2.shape[0], max_dim)
            width = min(img1.shape[1], img2.shape[1], max_dim)
            if height <= 0 or width <= 0:
                return 0.0

            if img1.shape[:2] != (height, width):
                img1 = cv2.resize(img1, (width, height), interpolation=cv2.INTER_AREA)
            if img2.shape[:2] != (height, width):
                img2 = cv2.resize(img2, (width, height), interpolation=cv2.INTER_AREA)

            img1_norm = img1.astype(np.float64) / 255.0
            img2_norm = img2.astype(np.float64) / 255.0

            flat1 = img1_norm.flatten()
            flat2 = img2_norm.flatten()
            if np.std(flat1) == 0.0 or np.std(flat2) == 0.0:
                return 1.0 if np.array_equal(flat1, flat2) else 0.0

            # Normalized cross-correlation; negative or zero correlation means unrelated structure
            correlation = np.corrcoef(flat1, flat2)[0, 1]
            if np.isnan(correlation):
                return 0.0

            return max(0.0, min(1.0, float(correlation)))

        except Exception as e:
            logger.debug(f"Error calculating image structural similarity: {e}")
            return 0.0

    def _filename_similarity(self, file1: dict, file2: dict) -> float:
        """Calculate similarity based on filename."""
        name1 = file1.get_name(with_extension=False).lower()
        name2 = file2.get_name(with_extension=False).lower()

        similarity = difflib.SequenceMatcher(None, name1, name2).ratio()
        return similarity

    def get_similarity_explanation(self, file1: dict, file2: dict) -> str:
        """Get explanation of why two files are considered similar."""
        explanations = []

        if self._files_have_same_hash(file1, file2):
            explanations.append("Identical content (same hash)")
            return "; ".join(explanations)

        for method in self.config.methods:
            try:
                if method == SimilarityMethod.HASH_PERCEPTUAL and self.config.enable_perceptual_hash:
                    similarity = self._perceptual_hash_similarity(file1, file2)
                    if similarity >= self.config.threshold:
                        explanations.append(f"Visual similarity: {similarity:.1%}")

                elif method == SimilarityMethod.CONTENT_TEXT and self.config.enable_content_similarity:
                    similarity = self._text_content_similarity(file1, file2)
                    if similarity >= self.config.threshold:
                        explanations.append(f"Text content similarity: {similarity:.1%}")

                elif method == SimilarityMethod.CONTENT_BINARY and self.config.enable_content_similarity:
                    similarity = self._binary_content_similarity(file1, file2)
                    if similarity >= self.config.threshold:
                        explanations.append(f"Binary content similarity: {similarity:.1%}")

                elif method == SimilarityMethod.IMAGE_STRUCTURAL and self.config.enable_image_similarity:
                    similarity = self._image_structural_similarity(file1, file2)
                    if similarity >= self.config.threshold:
                        explanations.append(f"Image structure similarity: {similarity:.1%}")

                elif method == SimilarityMethod.FILENAME_FUZZY and self.config.enable_filename_similarity:
                    similarity = self._filename_similarity(file1, file2)
                    if similarity >= self.config.threshold:
                        explanations.append(f"Filename similarity: {similarity:.1%}")

            except Exception:
                continue

        return "; ".join(explanations) if explanations else "Unknown similarity"
