"""Local filesystem storage provider implementation."""

import os
import hashlib
import logging
from typing import Dict, List, Tuple, Union, Optional, Set
import streamlit as st
import cv2

from app.file_operations import is_file_shortcut, is_file_hidden, is_file_for_system
from app.utils import get_file_info
from app.preview import preview_file_inline
from .base import BaseStorageProvider, ScanFilterOptions, BaseFile
from .exceptions import NoDuplicateException, NoFileFoundException

logger = logging.getLogger(__name__)


class LocalFile(BaseFile):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._md5_stamp: Optional[Tuple[int, int]] = None
        self._md5_hash: Optional[str] = None

    def get_id(self) -> str:
        return self.get('path', '')

    def get_extension(self) -> str:
        file_path = self.get('path', '')
        ext = os.path.splitext(file_path)[1].lower()
        return ext

    def get_name(self, with_extension: bool = True) -> str:
        base_name = os.path.basename(self.get_path())
        if not with_extension:
            base_name = os.path.splitext(base_name)[0]
        return base_name

    def get_file_hash(self) -> Optional[str]:
        """Compute MD5 hash of a file, caching by (size, mtime_ns)."""
        file_path = self.get_path()
        if not file_path:
            return None
        try:
            stat = os.stat(file_path)
            stamp = (stat.st_size, stat.st_mtime_ns)
            cached_hash = getattr(self, "_md5_hash", None)
            if cached_hash and getattr(self, "_md5_stamp", None) == stamp:
                return cached_hash

            hash_obj = hashlib.md5()
            with open(file_path, 'rb') as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    hash_obj.update(chunk)
            digest = hash_obj.hexdigest()
            self._md5_stamp = stamp
            self._md5_hash = digest
            return digest
        except (OSError, IOError):
            return None

    def get_content(self, max_bytes: Optional[int] = BaseFile.DEFAULT_MAX_CONTENT_BYTES) -> Optional[bytes]:
        """Return up to max_bytes of file content (or entire file if max_bytes is None)."""
        if max_bytes is not None and max_bytes <= 0:
            return b""
        try:
            with open(self.get_path(), 'rb') as f:
                return f.read() if max_bytes is None else f.read(max_bytes)
        except (OSError, IOError) as e:
            logger.debug(f"Error reading file content for {self.get_path()}: {e}")
            return None

    def get_image(self):
        img = cv2.imread(self.get_path(), cv2.IMREAD_GRAYSCALE)
        if img is None:
            raise FileNotFoundError(f"Could not read {self.get_path()}")
        return img


class LocalFileSystemProvider(BaseStorageProvider):
    """Local file system storage provider"""

    def __init__(self):
        super().__init__("Local File System")

    def authenticate(self) -> bool:
        """No authentication needed for local file system"""
        return True

    def get_directory_input_widget(self) -> Dict:
        """Return text input for local directory path"""

        # Detect if running in Docker container
        is_docker = self._is_running_in_docker()

        if is_docker:
            # Show available mount points for Docker users
            st.info("🐳 **Docker Mode Detected**")
            st.markdown("**Available directories to scan:**")
            st.markdown("- `/app/app/debug/` - Sample debug files")
            st.markdown("- `/app/app/test_data/` - Test data directory")
            st.markdown("- `/host_home/` - Host home directory (read-only)")
            st.markdown("- `/host_test_data/` - Host test data directory (read-only)")
            st.markdown("- Or enter any other mounted path")

            # Provide default directory suggestions for Docker
            default_dirs = [
                "/app/app/debug",
                "/app/app/test_data",
                "/host_test_data"
            ]
            default_index = 3
        else:
            # Show local system directory suggestions
            st.info("💻 **Local Mode**")
            st.markdown("**Common directories to scan:**")
            home_dir = os.path.expanduser("~")
            st.markdown(f"- `{home_dir}` - Home directory")
            st.markdown(f"- `{home_dir}/Documents` - Documents folder")
            st.markdown(f"- `{home_dir}/Downloads` - Downloads folder")
            st.markdown(f"- `{home_dir}/Pictures` - Pictures folder")
            st.markdown("- Or enter any other directory path")

            # Provide default directory suggestions for local
            default_dirs = [
                home_dir,
                os.path.join(home_dir, "Documents"),
                os.path.join(home_dir, "Downloads"),
                os.path.join(home_dir, "Pictures"),
                os.path.join(home_dir, "Desktop")
            ]
            # Filter out directories that don't exist
            default_dirs = [d for d in default_dirs if os.path.exists(d)]
            default_index = 0

        if default_index >= len(default_dirs):
            default_index = 0
        directory = st.selectbox(
            "Enter directory path:", options=default_dirs,
            accept_new_options=True, index=default_index
            )
        return {'path': directory, }
        # return directory

    def _is_running_in_docker(self) -> bool:
        """Detect if the application is running inside a Docker container"""
        try:
            # Method 1: Check for .dockerenv file
            if os.path.exists('/.dockerenv'):
                return True

            # Method 2: Check cgroup for docker
            with open('/proc/1/cgroup', 'r', encoding='utf-8') as f:
                content = f.read()
                if 'docker' in content or 'containerd' in content:
                    return True

            # Method 3: Check if running as PID 1 (common in containers)
            # and some Docker-specific environment variables exist
            if os.getpid() == 1 and any(
                env_var in os.environ for env_var in ['HOSTNAME', 'container']
            ):
                return True

        except (FileNotFoundError, OSError, PermissionError):
            # If we can't access these files, fall back to environment check
            pass

        # Method 4: Check for Docker-specific environment variables
        docker_env_vars = ['DOCKER_CONTAINER', 'KUBERNETES_SERVICE_HOST']
        if any(var in os.environ for var in docker_env_vars):
            return True

        # Method 5: Check if we're in the /app directory (common Docker pattern)
        if os.getcwd() == '/app' and os.path.exists('/app/requirements.txt'):
            return True

        return False

    def get_file_hash(self, file_path: str) -> Union[str, None]:
        """Compute the hash of a file."""
        hash_obj = hashlib.md5()
        try:
            with open(file_path, 'rb') as f:
                for chunk in iter(lambda: f.read(4096), b""):
                    hash_obj.update(chunk)
            return hash_obj.hexdigest()
        except (OSError, IOError):
            return None

    def find_duplicates_exact(
        self,
        all_files: List[dict],
        filters: ScanFilterOptions,
        *,
        update_progress=None,
    ) -> dict:
        """Find exact duplicates by MD5 and return groups of matching files."""
        file_dict: dict[str, list[dict]] = {}
        total_files = len(all_files)

        use_file_cache = (
            type(self).get_file_hash is LocalFileSystemProvider.get_file_hash
            and "get_file_hash" not in self.__dict__
        )
        for index, file_info in enumerate(all_files):
            if use_file_cache and isinstance(file_info, LocalFile):
                file_hash = file_info.get_file_hash()
            else:
                file_path = file_info['path']
                file_hash = self.get_file_hash(file_path)
            if file_hash:
                file_dict.setdefault(file_hash, []).append(file_info)

            if update_progress and total_files > 0 and index % 20 == 0:
                progress = (index + 1) / total_files
                update_progress(progress, f"Hashing files {index + 1}/{total_files}")

        exact_groups = {hash_key: files for hash_key, files in file_dict.items() if len(files) > 1}

        if update_progress and total_files > 0:
            update_progress(1.0, "Exact duplicate detection complete")

        return exact_groups

    def scan_directory(self, directory: dict, filters: ScanFilterOptions, update_progress=None) -> Dict[str, List[dict]]:
        """Scans directory and identify duplicates with optional filters."""
        folder_path = directory.get('path', '')
        if not folder_path or not os.path.exists(folder_path):
            return {}

        # Initial status message
        if update_progress:
            update_progress(0.0, "🔍 Scanning local directory for files...")

        try:
            # Collect all valid files first
            all_files: List[dict] = []
            for root, _, files in os.walk(folder_path):
                for file in files:
                    file_path = os.path.join(root, file)

                    # Skip files based on filters
                    if filters.exclude_shortcuts and is_file_shortcut(file_path, file):
                        continue
                    if filters.exclude_hidden and is_file_hidden(file_path, file):
                        continue
                    if filters.exclude_system and is_file_for_system(file_path, file):
                        continue

                    # Check file size
                    try:
                        file_size = os.path.getsize(file_path) / 1024  # Convert to KB
                        if file_size < filters.min_size_kb:
                            continue
                        if filters.max_size_kb > 0 and file_size > filters.max_size_kb:
                            continue
                    except OSError:
                        continue

                    # Skip subfolders if not requested
                    if not filters.include_subfolders and root != folder_path:
                        continue

                    # Python
                    lf = LocalFile({'path': file_path, 'id': file_path})
                    # logger.debug("scan_directory: appending file path=%s type=%s is_dict=%s repr=%s",
                    #             file_path, type(lf), isinstance(lf, dict), lf)
                    all_files.append(lf)

            if not all_files:
                from .exceptions import NoFileFoundException
                raise NoFileFoundException("No files found in the selected directory")

            if update_progress:
                update_progress(0.1, f"Found {len(all_files)} files. Analyzing for duplicates...")

            analysis_progress = self._make_progress_range(update_progress, 0.1, 1.0)
            return self.find_duplicates(all_files, filters, update_progress=analysis_progress)

        except (NoFileFoundException, NoDuplicateException) as e:
            raise e  # Forward the exception
        except Exception as e:
            st.error("Error scanning local directory")
            logger.exception(e)
            return {}

    def delete_files(self, files: List[dict]) -> bool:
        """Delete selected files"""
        try:
            for file in files:
                file_path = file['path']
                if os.path.exists(file_path):
                    os.remove(file_path)
            return True
        except OSError:
            return False

    def get_file_info(self, file: dict) -> dict:
        """Get file information"""
        file_path = file['path']
        logger.info("Getting file info for: %s", file_path)
        logger.info(file)
        return get_file_info(file_path)

    def preview_file(self, file: dict) -> None:
        """Preview file content"""
        file_path = file['path']
        preview_file_inline(file_path)

    def get_file_path(self, file: dict) -> str:
        """Get the formatted file path for display"""
        file_path = file['path']
        return os.path.abspath(file_path)

    def make_shortcut(self, source_file: dict, target_file: dict) -> bool:
        """Create a shortcut to source file at target location"""
        try:
            source_path = source_file['path']
            target_path = target_file['path']

            # If running in Docker, convert to relative path from target to source
            if self._is_running_in_docker():
                # Calculate the relative path from target's directory to source file
                target_dir = os.path.dirname(target_path)
                source_path = os.path.relpath(source_path, target_dir)
                logger.info("Docker detected - Using relative path from target dir:")
                logger.info("Target directory: %s", target_dir)
                logger.info("Relative source path: %s", source_path)

            # Delete target file first
            if os.path.exists(target_path):
                os.remove(target_path)

            # Create shortcut based on OS
            if os.name == 'nt':  # Windows
                import winshell
                with winshell.shortcut(target_path + '.lnk') as shortcut:
                    shortcut.path = source_path
                    shortcut.working_directory = os.path.dirname(target_path)
            else:  # Unix/Linux
                os.symlink(source_path, target_path)

            return True
        except Exception as e:
            logger.error("Failed to create shortcut: %s", str(e))
            return False

    def get_scan_success_msg(self, duplicate_groups: int, duplicate_files: int) -> str:
        """Returns custom success message after scan completion"""
        return f"Found {duplicate_groups} groups of similar/duplicate files containing {duplicate_files} total files."
