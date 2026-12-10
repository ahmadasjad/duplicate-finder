"""Module for similarity-based duplicate detection."""

import os
from collections import OrderedDict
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
            self.methods = [
                SimilarityMethod.HASH_EXACT,
                SimilarityMethod.HASH_PERCEPTUAL,
                SimilarityMethod.CONTENT_TEXT,
                SimilarityMethod.IMAGE_STRUCTURAL
            ]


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

        # Clear feature cache for new detection run
        self._feature_cache.clear()

        # Use optimized algorithm for large file sets
        if len(files) > self._optimization_threshold:
            logger.info("Using optimized similarity detection for %d files", len(files))
            result = self._find_similar_files_optimized(files, update_progress=update_progress)
        else:
            logger.info("Using standard similarity detection for %d files", len(files))
            result = self._find_similar_files_standard(files, update_progress=update_progress)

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

    def _find_similar_files_optimized(self, files: List[dict], update_progress=None) -> Dict[str, List[dict]]:
        """
        Optimized similarity detection using clustering and feature vector caching.
        Reduces O(n²) complexity by grouping files by type and using efficient comparisons.
        """
        logger.info("Starting optimized similarity detection")

        # Group files by type for more efficient comparison
        image_files = [f for f in files if f.is_image_file()]
        text_files = [f for f in files if f.is_text_file()]
        other_files = [f for f in files if not f.is_image_file() and not f.is_text_file()]

        logger.debug("File distribution - Images: %d, Text: %d, Other: %d",
                    len(image_files), len(text_files), len(other_files))

        similar_groups = {}
        group_index = 1
        total_groups = len([g for g in [image_files, text_files, other_files] if len(g) >= 2])
        processed_groups = 0

        # Process each file type group separately
        for file_group, group_name in [(image_files, "images"), (text_files, "text"), (other_files, "other")]:
            if len(file_group) < 2:
                continue

            logger.debug("Processing %s files: %d", group_name, len(file_group))

            # Report progress for group processing
            if update_progress:
                progress = processed_groups / total_groups if total_groups > 0 else 0
                update_progress(progress, f"Processing {group_name} files ({len(file_group)} files)")

            # Use clustering for large groups
            if len(file_group) > self._optimization_threshold // 3:
                group_results = self._find_similar_clustered(file_group, group_name)
            else:
                group_results = self._find_similar_files_standard(file_group)

            # Merge results
            for group in group_results.values():
                if len(group) > 1:
                    similar_groups[f"group_{group_index}"] = group
                    group_index += 1

            processed_groups += 1

        return similar_groups

    def _find_similar_clustered(self, files: List[dict], file_type: str) -> Dict[str, List[dict]]:
        """
        Use clustering-based approach for large file sets.
        Groups files by features first, then compares within clusters.
        """
        logger.info("Using clustering for %d %s files", len(files), file_type)

        # Extract feature vectors for all files
        feature_vectors = []
        file_to_vector = {}

        for file in files:
            vector = self._get_feature_vector(file, file_type)
            if vector is not None:
                feature_vectors.append(vector)
                file_to_vector[file.get_id()] = vector

        if len(feature_vectors) < 2:
            return {}

        # Use simple clustering based on feature similarity
        clusters = self._cluster_by_features(files, file_to_vector, file_type)

        # Find similar files within each cluster
        similar_groups = {}
        cluster_index = 1

        for cluster_files in clusters:
            if len(cluster_files) < 2:
                continue

            # Use standard comparison within cluster (smaller n)
            cluster_results = self._find_similar_files_standard(cluster_files)

            for group in cluster_results.values():
                if len(group) > 1:
                    similar_groups[f"cluster_{cluster_index}"] = group
                    cluster_index += 1

        return similar_groups

    def _get_feature_vector(self, file: dict, file_type: str) -> Optional[List[float]]:
        """Extract feature vector for clustering based on file type."""
        cache_key = f"{file.get_id()}_{file_type}"

        if cache_key in self._feature_cache:
            return self._feature_cache[cache_key]

        try:
            if file_type == "images" and file.is_image_file():
                # Use perceptual hash as feature vector
                phash = self._calculate_perceptual_hash(file)
                if phash is not None:
                    # Convert hash to binary feature vector
                    vector = [(phash >> i) & 1 for i in range(64)]
                    self._feature_cache[cache_key] = vector
                    return vector

            elif file_type == "text" and file.is_text_file():
                # Use bounded text content features
                content = self._read_bounded_content(file, self._MAX_TEXT_COMPARE_BYTES)
                if content:
                    text = content.decode('utf-8', errors='ignore')
                    # Simple features: length, line count, avg line length
                    lines = text.split('\n')
                    vector = [
                        len(text) / 10000.0,  # Normalized length
                        len(lines) / 100.0,   # Normalized line count
                        sum(len(line) for line in lines) / max(len(lines), 1) / 100.0  # Avg line length
                    ]
                    self._feature_cache[cache_key] = vector
                    return vector

            else:
                # For other files, use file size and name similarity as features
                size = self._get_file_size(file)
                if size is None:
                    content = self._read_bounded_content(file, self._MAX_BINARY_COMPARE_BYTES)
                    size = len(content) if content else 0
                name = file.get_name(with_extension=False).lower()

                # Simple features based on size and name length
                vector = [
                    size / (1024 * 1024.0),  # Size in MB
                    len(name) / 50.0,        # Normalized name length
                    hash(name) % 100 / 100.0  # Simple hash-based feature
                ]
                self._feature_cache[cache_key] = vector
                return vector

        except Exception as e:
            logger.debug(f"Error extracting features for {file.get_id()}: {e}")

        return None

    def _cluster_by_features(self, files: List[dict], file_to_vector: Dict[str, List[float]], file_type: str) -> List[List[dict]]:
        """
        Simple clustering algorithm based on feature vector similarity.
        Uses hierarchical clustering for small sets, binning for large sets.
        """
        if len(files) <= 10:
            # For small sets, put all files in one cluster
            return [files]

        # For larger sets, use binning based on primary features
        clusters = {}

        for file in files:
            vector = file_to_vector.get(file.get_id())
            if vector is None:
                continue

            if file_type == "images":
                # Cluster images by perceptual hash similarity
                cluster_key = tuple(vector[:8])  # Use first 8 bits as cluster key
            elif file_type == "text":
                # Cluster text by size and line count
                size_bin = int(vector[0] * 10)  # Bin by size
                cluster_key = f"text_{size_bin}"
            else:
                # Cluster other files by size
                size_bin = int(vector[0] * 10)  # Bin by size in MB
                cluster_key = f"other_{size_bin}"

            if cluster_key not in clusters:
                clusters[cluster_key] = []
            clusters[cluster_key].append(file)

        # Return clusters with at least 2 files
        return [cluster for cluster in clusters.values() if len(cluster) >= 2]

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
        hash1 = file1.get_file_hash()
        hash2 = file2.get_file_hash()
        return hash1 and hash2 and hash1 == hash2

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
