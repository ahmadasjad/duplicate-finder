from typing import Dict, List, Optional, Union, Any, TYPE_CHECKING
if TYPE_CHECKING:
    import numpy as np
"""Base class for storage providers."""

import logging
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Dict, List, Optional
from app.similarity import SimilarityDetector, SimilarityConfig, SimilarityMethod
from app.storage_providers.exceptions import NoDuplicateException

logger = logging.getLogger(__name__)

@dataclass
class ScanFilterOptions:
    """Options for filtering files during a scan."""
    exclude_shortcuts: bool = True
    exclude_hidden: bool = True
    exclude_system: bool = True
    min_size_kb: int = 0
    max_size_kb: int = 0
    include_subfolders: bool = True
    # Similarity detection options
    similarity_threshold: float = 1.0  # 1.0 = exact match, 0.95 = 95% similar, etc.
    enable_similarity_detection: bool = False
    enable_perceptual_hash: bool = True
    enable_content_similarity: bool = True
    enable_image_similarity: bool = True
    enable_filename_similarity: bool = False


class BaseStorageProvider(ABC):
    """Base class for all storage providers"""

    def __init__(self, name: str):
        self.name = name

    @abstractmethod
    def authenticate(self) -> bool:
        """Authenticate with the storage provider"""

    @abstractmethod
    def get_directory_input_widget(self) -> Optional[Dict[str, Any]]:
        """Return the appropriate Streamlit widget for directory input

        Returns:
            A dict containing directory/folder selection information (implementation-specific)
            or None when no widget/value is available.
        """

    @abstractmethod
    def scan_directory(self, directory: dict, filters: ScanFilterOptions, update_progress=None) -> Dict[str, List[dict]]:
        """Scan directory and return duplicate file groups

        Args:
            directory: Directory to scan
            filters: ScanFilterOptions object containing filter settings

        Returns:
            Dictionary mapping hash to list of duplicate file paths
        """

    @abstractmethod
    def delete_files(self, files: List[dict]) -> bool:
        """Delete specified files"""

    @abstractmethod
    def make_shortcut(self, source_file: dict, target_file: dict) -> bool:
        """
        Deletes the target file if it exists and creates a shortcut to the source file.

        Args:
            source_file: The file to create a shortcut for
            target_file: The location where the shortcut should be created

        Returns:
            True if successful, False otherwise
        """

    @abstractmethod
    def get_file_info(self, file: dict) -> dict:
        """Get file information"""

    @abstractmethod
    def get_file_path(self, file: dict) -> str:
        """Get the formatted file path for display"""

    @abstractmethod
    def preview_file(self, file: dict) -> None:
        """Preview file content

        Implementations perform UI rendering and return None.
        """

    def get_scan_success_msg(self, duplicate_groups: int, duplicate_files: int) -> str:  # pylint: disable=unused-argument
        """Returns custom success message after scan completion

        Args:
            duplicate_groups: Number of duplicate groups found
            duplicate_files: Total number of duplicate files found

        Returns:
            A formatted success message string
        """
        return f"Found {duplicate_groups} groups of duplicates."

    @abstractmethod
    def find_duplicates_exact(
        self,
        all_files: List[dict],
        filters: ScanFilterOptions,
        update_progress=None
    ) -> Dict[str, List[dict]]:
        """Find exact duplicate files by comparing hashes.

        Args:
            all_files: List of file dictionaries to analyze
            filters: Filter options for file scanning
            update_progress: Optional callback for progress updates (progress: float, status: str)

        Returns:
            Dictionary mapping hash/group ID to list of duplicate files.
            Only groups with more than one file should be included.
        """
        pass

    def _build_similarity_detector(self, filters: ScanFilterOptions) -> SimilarityDetector:
        """Create a SimilarityDetector configured from scan filter options."""
        similarity_config = SimilarityConfig(
            threshold=filters.similarity_threshold,
            enable_perceptual_hash=filters.enable_perceptual_hash,
            enable_content_similarity=filters.enable_content_similarity,
            enable_image_similarity=filters.enable_image_similarity,
            enable_filename_similarity=filters.enable_filename_similarity,
        )
        return SimilarityDetector(similarity_config)

    def get_similarity_explanation(self, file1: dict, file2: dict, filters: ScanFilterOptions) -> str:
        """Get explanation of why two files are considered similar."""
        if not filters.enable_similarity_detection or filters.similarity_threshold >= 1.0:
            return "Identical files (same hash)"

        detector = self._build_similarity_detector(filters)
        try:
            return detector.get_similarity_explanation(file1, file2)
        finally:
            detector.close()

    def find_duplicates_similar(self, all_files: List[dict], filters: ScanFilterOptions, exact_groups, update_progress=None) -> dict:
        """Run SimilarityDetector on provided file entries and return similar groups."""
        logger.info("Using similarity detection with threshold: %s", filters.similarity_threshold)

        # Remove all but one file from each exact group from all_files
        exact_file_paths = set()
        for group in exact_groups.values():
            # Keep the first file, remove the rest
            for file in group[1:]:
                exact_file_paths.add(file.get_id())
        filtered_files = [f for f in all_files if f.get_id() not in exact_file_paths]

        detector = self._build_similarity_detector(filters)
        try:
            # SimilarityDetector expects entries with 'path' key
            return detector.find_similar_files(filtered_files, update_progress=update_progress)
        finally:
            detector.close()

    def _merge_exact_and_similar(self, exact_groups: dict, similar_groups: dict) -> dict:
        """Merge exact and similar duplicate groups into a single dictionary."""
        merged = {}
        idx = 1

        # Add exact groups first
        for group in exact_groups.values():
            merged[f"group_{idx}"] = group
            idx += 1

        # Add similar groups next
        for group in similar_groups.values():
            merged[f"group_{idx}"] = group
            idx += 1

        if not merged:
            raise NoDuplicateException("No duplicate files found in the selected folder.")

        return merged

    @staticmethod
    def _clamp_progress(progress: float) -> float:
        """Clamp a progress value to [0.0, 1.0], treating non-finite inputs as 0.0."""
        if not isinstance(progress, (int, float)) or isinstance(progress, bool) or not math.isfinite(progress):
            return 0.0
        return max(0.0, min(1.0, float(progress)))

    @classmethod
    def _make_progress_range(cls, update_progress, start: float, end: float):
        """Wrap update_progress to map [0.0, 1.0] into clamped [start, end]."""
        if not update_progress:
            return None

        clamped_start = cls._clamp_progress(start)
        clamped_end = max(clamped_start, cls._clamp_progress(end))
        span = clamped_end - clamped_start

        def _scoped_progress(progress: float, status: str = "") -> None:
            normalized = cls._clamp_progress(progress)
            mapped = cls._clamp_progress(clamped_start + span * normalized)
            update_progress(mapped, status)

        return _scoped_progress

    def find_duplicates(self, all_files: List[dict], filters: ScanFilterOptions, update_progress = None) -> Dict:
        """Find duplicate files in the storage provider."""
        use_similarity = filters.enable_similarity_detection and filters.similarity_threshold < 1.0
        exact_progress = self._make_progress_range(
            update_progress,
            0.0,
            0.4 if use_similarity else 1.0,
        )
        exact_groups = self.find_duplicates_exact(all_files, filters, update_progress=exact_progress)

        # If similarity is not enabled or threshold is exact, return exact groups
        if not use_similarity:
            if not exact_groups:
                raise NoDuplicateException("No duplicate files found in the selected folder.")
            return exact_groups

        # Run similarity across remaining files
        similar_progress = self._make_progress_range(update_progress, 0.4, 1.0)
        similar_groups = self.find_duplicates_similar(all_files, filters, exact_groups, update_progress=similar_progress)
        logger.info("Found %d similar groups", len(similar_groups))

        return self._merge_exact_and_similar(exact_groups, similar_groups)


class BaseFile(dict, ABC):
    DEFAULT_MAX_CONTENT_BYTES = 10 * 1024 * 1024  # 10 MB safety cap

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._image_extensions = {'.jpg', '.jpeg', '.png', '.bmp', '.gif', '.tiff', '.webp'}
        self._text_extensions = {'.txt', '.md', '.py', '.js', '.html', '.css', '.json', '.xml', '.csv'}

    @abstractmethod
    def get_id(self) -> str:
        """Return unique identifier for this file."""
        pass

    @abstractmethod
    def get_extension(self) -> str:
        """Return file extension (e.g., '.jpg', '.pdf')."""
        pass

    @abstractmethod
    def get_file_hash(self) -> Optional[str]:
        """Return MD5 hash for this file, or None if unavailable."""
        pass

    @abstractmethod
    def get_name(self, with_extension: bool = True) -> str:
        """Return file name, optionally without extension."""
        pass

    @abstractmethod
    def get_content(self, max_bytes: Optional[int] = DEFAULT_MAX_CONTENT_BYTES) -> Optional[bytes]:
        """Return up to max_bytes of file content (unbounded if None), or None if unavailable."""
        pass

    @abstractmethod
    def get_image(self) -> Optional[Union[bytes, 'np.ndarray']]:
        """Return image data (implementation-specific format).

        Common implementations return a grayscale numpy ndarray. Some
        implementations may return raw bytes. Return None when image data
        is not available.
        """
        pass

    def is_image_file(self) -> bool:
        """Check if file is an image."""
        return self.get_extension() in self._image_extensions

    def is_text_file(self) -> bool:
        """Check if file is a text file."""
        return self.get_extension() in self._text_extensions

    def get_path(self) -> str:
        return self.get('path', '')

    # ✅ Example custom helpers
    def get_keys(self):
        return list(self.keys())

    def get_values(self):
        return list(self.values())

    def get_items(self):
        return list(self.items())

    def find_by_value(self, value):
        """Return list of keys matching the given value"""
        return [k for k, v in self.items() if v == value]

    def merge(self, other):
        """Merge another dict or SmartDict"""
        self.update(other)
        return self

    def to_dict(self):
        """Return a plain dict copy (useful if further conversion needed)"""
        return dict(self)

    def __repr__(self):
        return f"{self.__class__.__name__}({super().__repr__()})"
