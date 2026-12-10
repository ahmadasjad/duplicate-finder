"""Google Drive storage provider implementation."""

import os
import logging
import time
from typing import Dict, List, Optional, Union
import io
import asyncio
from threading import Thread

import requests
import streamlit as st

from .google_utils import extract_file_id_and_name, get_enriched_file_info, CREDENTIALS_FILE
from ...config import (
    GDRIVE_SCAN_MEDIA_PREFETCH_PROGRESS_PORTION,
    GDRIVE_PREFETCH_BATCH_SIZE,
    GDRIVE_PREFETCH_MAX_MEMORY_MB,
)
from ..base import BaseStorageProvider, ScanFilterOptions, BaseFile
from ..exceptions import NoDuplicateException, NoFileFoundException
from ...utils import get_thumbnail_from_image_data
from .authenticator import GoogleAuthenticator
from PIL import Image
import numpy as np

logger = logging.getLogger(__name__)


def log_scan_summary(*,total_files, processed_files, skipped_no_hash, skipped_filters, duplicates, file_dict):
    """Log and display scan summary"""
    logger.info("📊 **Scan Summary:**")
    logger.info("- Total files found: %d", total_files)
    logger.info("- Files processed: %d", processed_files)
    logger.info("- Files skipped (no MD5): %d", skipped_no_hash)
    logger.info("- Files skipped (filters): %d", skipped_filters)
    logger.info("- Duplicate groups found: %d", len(duplicates))
    if processed_files > 0:
        logger.info("**All processed files with hashes:**")
        for hash_key, files in file_dict.items():
            hash_display = hash_key[:16] + "..." if len(hash_key) > 16 else hash_key
            logger.debug("**Hash %s:** %d file(s)", hash_display, len(files))
            for file in files:
                md5_display = file['md5_hash'][:8] + "..." if file['md5_hash'] != 'fallback' and len(file['md5_hash']) > 8 else file['md5_hash']
                logger.debug("  - %s (%s bytes, MD5: %s)", file['name'], file['size'], md5_display)
    if duplicates:
        for i, (hash_key, files) in enumerate(list(duplicates.items())[:3]):
            logger.info("**Group %d:** %d files", i+1, len(files))
            for file in files:
                hash_type = "MD5" if file.get('has_md5') else "Name+Size"
                logger.debug("  - %s (%s)", file['name'], hash_type)

        if len(duplicates) > 3:
            logger.info("... and %d more groups", len(duplicates) - 3)

        # # Show some details about the duplicates found
        # for i, (hash_key, files) in enumerate(list(duplicates.items())[:3]):  # Show first 3 groups
        #     logger.info("**Group %d:** %d files", i+1, len(files))
        #     for file in files:
        #         hash_type = "MD5" if file.get('has_md5') else "Name+Size"
        #         logger.debug("  - %s (%s)", file['name'], hash_type)

        # if len(duplicates) > 3:
        #     logger.info("... and %d more groups", len(duplicates) - 3)


class GoogleDriveProvider(BaseStorageProvider):
    """Google Drive storage provider with OAuth2 authentication

    Uses composition to delegate authentication functionality to GoogleAuthenticator,
    maintaining clear separation of concerns between storage operations and authentication.
    """

    # Configurable fraction of scan progress reserved for media prefetch
    _SCAN_MEDIA_PREFETCH_PROGRESS_PORTION = GDRIVE_SCAN_MEDIA_PREFETCH_PROGRESS_PORTION

    def __init__(self):
        super().__init__("Google Drive")
        # Initialize authentication through composition
        self.authenticator = GoogleAuthenticator()
        # Expose google_service for provider operations
        self.google_service = self.authenticator.google_service

    def _run_coroutine(self, awaitable):
        """Run async coroutine in sync context.

        TODO: This creates new event loops which could cause threading issues in Streamlit.
              Consider refactoring to use native async/await or a more robust async bridge.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(awaitable)

        if loop.is_running():
            result_holder: Dict[str, object] = {}
            error_holder: Dict[str, BaseException] = {}

            def runner():
                new_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(new_loop)
                try:
                    result_holder["value"] = new_loop.run_until_complete(awaitable)
                except BaseException as exc:  # pragma: no cover - defensive guard
                    error_holder["error"] = exc
                finally:
                    new_loop.close()
                    gs = getattr(self, "google_service", None)
                    drive_cache = getattr(gs, "drive_cache", None) if gs is not None else None
                    if drive_cache is not None and hasattr(drive_cache, "close"):
                        try:
                            drive_cache.close()
                        except Exception:
                            pass

            thread = Thread(target=runner, daemon=True)
            thread.start()
            thread.join()

            if error_holder:
                raise error_holder["error"]

            return result_holder.get("value")

        return loop.run_until_complete(awaitable)

    def authenticate(self) -> bool:
        """Simple authentication check."""
        logger.debug("Checking Google Drive authentication")
        return self.google_service.authenticate()

    def switch_account(self) -> None:
        """Sign out of the current Google Drive account and initiate re-authentication."""
        self.google_service.disconnect(start_auth_flow=True)

    def _check_dependencies(self):
        """Check for required Google Drive dependencies and credentials file."""
        if not os.path.exists(CREDENTIALS_FILE):
            st.error("📋 **Setup Required**")
            st.markdown("""
            **To enable Google Drive integration:**

            1. Go to [Google Cloud Console](https://console.cloud.google.com/)
            2. Create a new project or select existing one
            3. Enable the Google Drive API
            4. Create OAuth 2.0 credentials (Desktop application)
            5. Download the credentials JSON file
            6. Rename it to `credentials.json` and place it in the project root

            **Note:** This is a development setup. Production deployments should use proper credential management.
            """)
            return False
        return True

    def _handle_folder_selection(self, folders):
        """Handle folder selection UI and return folder info or None."""
        folder_options = [("root", "My Drive")]
        for folder in folders:
            display_name = f"{folder['name']}"
            folder_options.append((folder['id'], display_name))
        if folder_options:
            selected_folder = st.selectbox(
                "Select Google Drive folder to scan:",
                folder_options,
                help="Choose a folder to scan for duplicate files",
                accept_new_options=True,
                format_func=lambda x: f"{x[1]}" if isinstance(x, tuple) else x
            )
            logger.debug("Selected folder raw: %s", selected_folder)
            if isinstance(selected_folder, tuple):
                folder_id = selected_folder[0]
            else:
                folder_id = self.google_service.get_folder_id_from_path(selected_folder)
            logger.debug("Selected folder ID: %s", folder_id)
            return {
                'folder_id': folder_id,
            }

        st.info("No accessible folders found in Google Drive")
        return {
            'folder_id': "root",
        }

    def get_directory_input_widget(self):
        """Return widget for Google Drive folder selection"""
        if not self._check_dependencies():
            return None

        if not self.google_service.is_user_authenticated():
            if self.authenticator.handle_authentication_flow():
                return None
            return None
        user_info = self.authenticator.get_user_info()
        status_col, action_col = st.columns([4, 1])
        with status_col:
            if user_info:
                st.success(f"✅ Connected to Google Drive as **{user_info['name']}** ({user_info['email']})")
            else:
                st.success("✅ Connected to Google Drive")
        with action_col:
            if st.button(
                "🔄 Change Account",
                key="gdrive_change_account",
                help="Sign out of the current Google Drive account and connect another one.",
            ):
                self.switch_account()
                st.rerun()
        try:
            folders, _ = self._run_coroutine(self.google_service.get_folders(parent_folder_id='root', per_page=50))
            folders = [{"name": f"My Drive/{folder['name']}", "id": folder['id']} for folder in folders]
            return self._handle_folder_selection(folders)
        except Exception as e:
            st.error("Error accessing Google Drive")
            logger.exception(e)
            return None

    async def _collect_files(self, folder_id, recursive, update_progress=None):
        """Collect all files from the specified folder (recursively if needed)"""
        all_files = []
        if recursive:
            update_progress(0.05, "Discovering folders and files recursively...") if update_progress else None
            all_files = await self.google_service.get_files_recursive(
                parent_folder_id=folder_id,
            )
        else:
            update_progress(0.05, "Fetching file list from Google Drive...") if update_progress else None
            page_token = None
            while True:
                files, page_token = await self.google_service.get_files(
                    parent_folder_id=folder_id,
                    page_token=page_token,
                )
                all_files.extend(files)
                if not page_token:
                    break
        # logger.debug('all_files collected: %d', len(all_files))
        # logger.debug(all_files)

        return [GoogleDriveFile(drive=self.google_service, **f) for f in all_files]

    def _prefetch_media_for_scan(self, files: List[dict], *, update_progress=None):
        if not files:
            return

        # Configuration for batch processing
        BATCH_SIZE = GDRIVE_PREFETCH_BATCH_SIZE

        file_ids: List[str] = []
        mime_types: Dict[str, Optional[str]] = {}
        for file_obj in files:
            if not isinstance(file_obj, dict):
                continue
            file_id = file_obj.get('id')
            if not file_id or file_id in mime_types:
                continue
            file_ids.append(file_id)
            mime_types[file_id] = file_obj.get('mimeType')
        if not file_ids:
            return

        progress_offset = 0.05
        progress_span = min(
            self._clamp_progress(self._SCAN_MEDIA_PREFETCH_PROGRESS_PORTION),
            1.0 - progress_offset,
        )

        if update_progress:
            update_progress(progress_offset, f"Prefetching media for {len(file_ids)} files...")

        def progress_callback(progress: float, status: Optional[str]):
            if not update_progress:
                return
            scaled = progress_offset + progress_span * self._clamp_progress(progress)
            update_progress(
                self._clamp_progress(min(scaled, progress_offset + progress_span)),
                status or "Downloading media from Google Drive",
            )

        # Process files in batches
        for i in range(0, len(file_ids), BATCH_SIZE):
            batch = file_ids[i:i + BATCH_SIZE]
            batch_progress = i / len(file_ids)

            if update_progress:
                update_progress(
                    self._clamp_progress(progress_offset + progress_span * batch_progress),
                    f"Downloading batch {i//BATCH_SIZE + 1}/{(len(file_ids) + BATCH_SIZE - 1)//BATCH_SIZE}...",
                )

            try:
                # Warm SQLite disk cache without loading already-cached blobs or
                # retaining raw media buffers in memory on scanned file dicts.
                uncached_ids = [
                    file_id
                    for file_id in batch
                    if not self.google_service.drive_cache.has_cached_media(file_id)
                ]

                if uncached_ids:
                    batch_mime_types = {fid: mime_types.get(fid) for fid in uncached_ids}
                    self._run_coroutine(
                        self.google_service.prefetch_media(
                            uncached_ids,
                            is_thumbnail=False,
                            cache_only=True,
                            mime_types=batch_mime_types,
                            progress_callback=lambda p, s: progress_callback(
                                batch_progress + (p * len(uncached_ids) / len(file_ids)),
                                s,
                            ),
                        )
                    )

            except Exception as exc:
                logger.exception("Failed to prefetch batch of Google Drive media: %s", exc)
                continue

        if update_progress:
            update_progress(self._clamp_progress(progress_offset + progress_span), "Media download completed")

    def _apply_file_filters(self, file_info, filters: ScanFilterOptions):
        """Apply filters to a file and return skip reason if any, else None"""
        file_name = file_info.get('name', '')
        file_size_bytes = int(file_info.get('size') or 0)
        file_size_kb = file_size_bytes / 1024
        if filters.exclude_hidden and file_name.startswith('.'):
            return "hidden file"
        if file_size_kb < filters.min_size_kb:
            return f"too small ({file_size_kb:.1f} KB < {filters.min_size_kb} KB)"
        if filters.max_size_kb > 0 and file_size_kb > filters.max_size_kb:
            return f"too large ({file_size_kb:.1f} KB > {filters.max_size_kb} KB)"
        return None

    def group_by_hash(self, file_info, file_dict, skipped_no_hash):
        """Process a single file: calculate hash, group, and update counters"""
        file_name = file_info.get('name', '')
        file_size_bytes = int(file_info.get('size') or 0)
        file_hash = file_info.get('md5Checksum')
        if not file_hash:
            file_hash = f"fallback_{file_name}_{file_size_bytes}"
            skipped_no_hash += 1

        if file_hash not in file_dict:
            file_dict[file_hash] = []
        file_info.update({
            'url': file_info.get('webViewLink', ''),
            'has_md5': bool(file_info.get('md5Checksum')),
            'md5_hash': file_info.get('md5Checksum', file_hash),
        })
        file_dict[file_hash].append(file_info)

        return skipped_no_hash

    def find_duplicates_exact(self, all_files: list[dict], filters: ScanFilterOptions, update_progress=None) -> Dict:
        file_dict: dict[str, list[dict]] = {}
        skipped_no_hash = 0
        skipped_filters = 0
        total_files = len(all_files)

        for i, file_info in enumerate(all_files):
            try:
                # Update progress
                if update_progress and i % 5 == 0:  # Update progress at every 5 files
                    progress = (i + 1) / total_files
                    update_progress(progress, f"Processing files: {i+1}/{total_files}")

                # Apply filters
                skip_reason = self._apply_file_filters(
                    file_info,
                    filters
                )
                if skip_reason:
                    skipped_filters += 1
                    continue

                skipped_no_hash = self.group_by_hash(file_info, file_dict, skipped_no_hash)

            except Exception as e:
                # Skip files that cause errors
                st.write(f"Error processing {file_info.get('name', 'unknown')}: {e}")
                continue

        # Filter to only return groups with duplicates
        duplicates = {k: v for k, v in file_dict.items() if len(v) > 1}
        return duplicates

    def scan_directory(self, directory: dict, filters: ScanFilterOptions, update_progress=None) -> Dict[str, List[dict]]:
        """Scan Google Drive directory for duplicates"""

        if not self.google_service.is_user_authenticated():
            st.error("Not authenticated with Google Drive")
            return {}

        # Handle both old string format and new dict format
        recursive = filters.include_subfolders
        if isinstance(directory, dict):
            folder_id = directory.get('folder_id', 'root')
            # recursive = directory.get('recursive', False)
        else:
            folder_id = directory
            # recursive = False

        # Initial status message
        update_progress(0.0, "🔍 Scanning Google Drive for duplicates...") if update_progress else None

        try:
            # Get all files from the specified folder and subfolders
            start_time = time.time()
            all_files = self._run_coroutine(
                self._collect_files(folder_id, recursive, update_progress=update_progress)
            )
            total_files = len(all_files)
            elapsed_time = time.time() - start_time
            logger.debug("Collected %d files in %.2f seconds", total_files, elapsed_time)

            if total_files == 0:
                raise NoFileFoundException("No files found in the selected folder")

            filtered_files = [
                file_info for file_info in all_files
                if self._apply_file_filters(file_info, filters) is None
            ]
            if not filtered_files:
                raise NoFileFoundException("No files matching the scan filters found in the selected folder")

            # Only prefetch media if similarity detection is enabled and threshold < 1
            if filters.enable_similarity_detection and filters.similarity_threshold < 1.0:
                self._prefetch_media_for_scan(filtered_files, update_progress=update_progress)
                prefetch_end = self._clamp_progress(
                    0.05 + self._clamp_progress(self._SCAN_MEDIA_PREFETCH_PROGRESS_PORTION)
                )
                analysis_start = max(0.25, prefetch_end) if prefetch_end < 0.99 else prefetch_end
            else:
                logger.debug("Skipping media prefetch - exact matching or similarity detection disabled")
                analysis_start = 0.25

            if update_progress:
                update_progress(analysis_start, f"Found {len(filtered_files)} files. Analyzing for duplicates...")

            analysis_progress = self._make_progress_range(update_progress, analysis_start, 1.0)
            return self.find_duplicates(filtered_files, filters, update_progress=analysis_progress)
        except (NoDuplicateException, NoFileFoundException) as e:
            raise e # forward the exception
        except Exception as e:
            st.error("Error scanning Google Drive")
            logger.exception(e)
            return {}

    def delete_files(self, files: List[dict]) -> bool:
        """Delete files from Google Drive"""
        if not self.google_service.is_user_authenticated():
            st.error("Not authenticated with Google Drive")
            return False

        try:
            success_count = 0
            total_count = len(files)

            for file_path in files:
                file_id, file_name = extract_file_id_and_name(file_path)
                if file_id and self._delete_single_file(file_id, file_name):
                    success_count += 1

            return self._process_deletion_results(success_count, total_count)

        except Exception as e:
            st.error("Error during file deletion")
            logger.exception(e)
            return False

    def _delete_single_file(self, file_id: str, file_name: str) -> bool:
        """Delete/Trash a single file from Google Drive"""
        try:
            # Move the file to trash instead of permanent deletion
            self.google_service.get_file_service().update(
                fileId=file_id,
                body={'trashed': True}
            ).execute()
            st.success(f"✅ Moved '{file_name}' to trash")
            # Also delete local cache entries related to this file
            try:
                self.google_service.drive_cache.delete_file_cache(file_id)
            except Exception:
                logger.debug("Failed to remove local cache for file %s", file_id, exc_info=True)
            return True
        except Exception as e:
            st.error(f"❌ Failed to delete '{file_name}'")
            logger.exception(e)
            return False

    def _process_deletion_results(self, success_count: int, total_count: int) -> bool:
        """Process and display the results of batch deletion"""
        if success_count == total_count:
            st.success(f"Successfully moved {success_count} files to trash")
            return True
        if success_count > 0:
            st.warning(f"Moved {success_count}/{total_count} files to trash")
            return True
        return False

    def get_scan_success_msg(self, duplicate_groups: int, duplicate_files: int) -> str:
        """Return a custom success message for Google Drive scan completion"""
        return f"✅ Scan complete! Found {duplicate_groups} groups containing {duplicate_files} duplicate files."

    def get_file_info(self, file: dict) -> dict:
        """
        Get Google Drive file info
        base has type as str, but Google Drive files are dicts
        so we need to handle both cases.
        """
        return get_enriched_file_info(file)

    def prefetch_media_for_files(
        self,
        files: List[dict],
        *,
        thumbnails_only: bool = True,
        batch_size: int | None = None,
        max_workers: int | None = None,
        progress_callback=None
    ) -> Dict[str, Union[bytes, None]]:
        """
        Prefetch media blobs for multiple files using concurrent Google Drive requests.

        Args:
            files: Sequence of Google Drive file dictionaries
            thumbnails_only: Whether to fetch thumbnails instead of full media
            batch_size: Unused placeholder for backward compatibility
            max_workers: Optional override for request concurrency
            progress_callback: Optional callable receiving (progress_float, status_text)
        """
        if not files:
            return {}

        file_map: Dict[str, dict] = {}
        for file_obj in files:
            if not isinstance(file_obj, dict):
                continue
            file_id = str(file_obj.get('id', '')).strip()
            if not file_id or file_id in file_map:
                continue
            file_map[file_id] = file_obj

        if not file_map:
            return {}

        def progress_wrapper(progress: float, status: Optional[str]):
            if progress_callback:
                progress_callback(progress, status)

        try:
            results = self._run_coroutine(
                self.google_service.prefetch_media(
                    file_map.keys(),
                    is_thumbnail=thumbnails_only,
                    concurrency=max_workers,
                    progress_callback=progress_wrapper,
                )
            ) or {}
        except Exception as exc:
            logger.exception("Failed to prefetch Google Drive media for UI: %s", exc)
            return {}

        storage_key = '_prefetched_thumbnail' if thumbnails_only else '_prefetched_media'
        max_memory_bytes = max(0, int(GDRIVE_PREFETCH_MAX_MEMORY_MB)) * 1024 * 1024
        retained_bytes = 0
        for file_id, content in results.items():
            if content is None:
                continue
            target = file_map.get(file_id)
            if target is None:
                continue
            if max_memory_bytes <= 0 or retained_bytes + len(content) > max_memory_bytes:
                logger.debug(
                    "Skipping in-memory attachment for %s: prefetch memory budget (%d MB) reached",
                    file_id,
                    GDRIVE_PREFETCH_MAX_MEMORY_MB,
                )
                continue
            target[storage_key] = content
            retained_bytes += len(content)

        return results

    def preview_file(self, file: dict):
        """Preview Google Drive file - only handles preview content, no layout"""
        if not isinstance(file, dict):
            st.info("File preview not available for this Google Drive file")
            return

        mime_type = file.get('mimeType', '')

        # Handle different file types
        if mime_type.startswith('image/'):
            self._preview_image(file)
        elif mime_type == 'application/pdf':
            self._preview_pdf(file)
        else:
            st.info("📁 'Open in Google Drive'")

    def get_file_extra_info(self, file_path: str) -> dict:
        """Get Google Drive specific extra information for UI display"""
        if isinstance(file_path, dict):
            file_info = file_path
            web_link = file_info.get('webViewLink', '')
            file_id = file_info.get('id', '')
            mime_type = file_info.get('mimeType', '')

            extra_info = {
                'web_link': web_link,
                'file_id': file_id,
                'mime_type': mime_type,
                'links': []
            }

            # Add Google Drive link
            if web_link:
                extra_info['links'].append({
                    'text': '🔗 Open in Google Drive',
                    'url': web_link
                })

            # Additional viewing options for images
            if file_id and mime_type.startswith('image/'):
                # Direct download link
                download_url = f"https://drive.google.com/uc?id={file_id}&export=download"
                extra_info['links'].append({
                    'text': '📥 Download Image',
                    'url': download_url
                })

                # Preview link
                preview_url = f"https://drive.google.com/file/d/{file_id}/view"
                extra_info['links'].append({
                    'text': '👁️ Preview in New Tab',
                    'url': preview_url
                })

            return extra_info

        return {'links': []}

    def get_file_path(self, file: dict) -> str:
        """Get the formatted file path for Google Drive files"""
        try:
            parent_id: list = file.get('parents', [])[0]
        except IndexError:
            return file.get('name', 'Unknown')
        folder_path = self.google_service.get_folder_path_from_id(parent_id)
        return f"/{folder_path}/{file.get('name', 'Unknown')}"

    def _create_image_thumbnail(self, image_data: bytes, file_name: str) -> bool:
        """Create and display a square thumbnail from image data"""
        try:
            thumbnail = get_thumbnail_from_image_data(image_data)
            st.image(thumbnail, width=250)
            return True

        except Exception as e:
            # Fallback to basic display if thumbnail creation fails
            st.image(image_data, caption=f"Preview of {file_name}", width=250)
            logger.warning("⚠️ Could not create thumbnail: %s", e)
            return True

    def _handle_image_download(self, file: dict) -> bool:
        """Download and display image from Google Drive"""
        file_id = file.get('id', '')
        file_name = file.get('name', 'Unknown')

        prefetched = file.get('_prefetched_thumbnail') or file.get('_prefetched_media')
        if prefetched:
            return self._create_image_thumbnail(prefetched, file_name)

        if not file_id:
            return False

        try:
            file_content = self.google_service.get_file_media(file_id=file_id)
            return self._create_image_thumbnail(file_content, file_name) if file_content else False
        except Exception as e:
            logger.exception(e)
            return False

    def _try_thumbnail_preview(self, file_id: str, file_name: str) -> bool:
        """Try to display image using Google Drive thumbnail API"""
        try:
            st.info("🔄 Trying thumbnail preview...")
            thumbnail_url = f"https://drive.google.com/thumbnail?id={file_id}&sz=w250"

            response = requests.head(thumbnail_url, timeout=10)
            if response.status_code == 200:
                st.image(thumbnail_url, caption=f"Preview of {file_name}", width=250)
                st.caption("📌 Thumbnail preview")
                return True
            return False
        except Exception:
            return False

    def _show_image_fallback_options(self):
        """Show fallback options when image preview fails"""
        st.info("🖼️ **Image Preview Options:**")
        st.write("• Click 'Open in Google Drive' to view the full image")
        st.write("• Click 'Preview in New Tab' for a larger view")
        st.write("• Click 'Download Image' to save locally")

    def _preview_pdf(self, file: dict):
        """Handle PDF file preview"""
        file_id = file.get('id', '')
        if not file_id:
            return

        prefetched = file.get('_prefetched_media')
        if prefetched:
            from ...preview import preview_blob_inline
            preview_blob_inline(prefetched, 'pdf')
            return

        try:
            pdf_content = self.google_service.get_file_media(file_id=file_id)
            if pdf_content:
                from ...preview import preview_blob_inline
                preview_blob_inline(pdf_content, 'pdf')
        except Exception as e:
            st.error(f"Error previewing PDF: {str(e)}")
            # Fallback to direct link if preview fails
            pdf_embed_url = f"https://drive.google.com/file/d/{file_id}/preview"
            st.markdown(f"**📖 [View PDF]({pdf_embed_url})**")

    def _preview_image(self, file: dict) -> bool:
        """Handle image file preview with multiple fallback options"""
        file_id = file.get('id', '')
        file_name = file.get('name', 'Unknown')

        if not file_id:
            st.info("📋 Click the links above to view this image in Google Drive")
            return False

        # Try direct download first
        preview_success = self._handle_image_download(file)

        # If direct download failed, try thumbnail
        if not preview_success:
            preview_success = self._try_thumbnail_preview(file_id, file_name)

        # If both methods failed, show fallback options
        if not preview_success:
            self._show_image_fallback_options()

        return preview_success

    def make_shortcut(self, source_file: dict, target_file: dict) -> bool:
        """Create a shortcut in Google Drive replacing target_file with a link to source_file."""
        if not self.google_service.is_user_authenticated():
            logger.error("Google Drive not authenticated")
            return False

        file_service = self.google_service.get_file_service()
        if not file_service:
            logger.error("Google Drive file service is not initialized")
            return False

        created_shortcut_id = None
        try:
            source_id = (source_file or {}).get('id')
            target_id = (target_file or {}).get('id')

            if not source_id or not target_id or source_id == target_id:
                logger.error("Invalid file IDs for shortcut creation")
                return False

            parents = target_file.get('parents')
            if not parents:
                try:
                    meta = file_service.get(
                        fileId=target_id,
                        fields='parents',
                        supportsAllDrives=True,
                    ).execute()
                    parents = meta.get('parents', [])
                except Exception:
                    parents = []

            shortcut_metadata = {
                'mimeType': 'application/vnd.google-apps.shortcut',
                'shortcutDetails': {
                    'targetId': source_id
                },
                'name': target_file.get('name', 'Shortcut')
            }
            if parents:
                shortcut_metadata['parents'] = list(parents)

            # Create shortcut first so target_file is not lost if creation fails
            created = file_service.create(
                body=shortcut_metadata,
                fields='id',
                supportsAllDrives=True,
            ).execute()
            created_shortcut_id = created.get('id') if isinstance(created, dict) else None

            # Move target file to trash (consistent with _delete_single_file)
            file_service.update(
                fileId=target_id,
                body={'trashed': True},
                supportsAllDrives=True,
            ).execute()

            try:
                self.google_service.drive_cache.delete_file_cache(target_id)
            except Exception:
                logger.debug("Failed to remove local cache for file %s", target_id, exc_info=True)

            return True

        except Exception as e:
            if created_shortcut_id:
                try:
                    file_service.update(
                        fileId=created_shortcut_id,
                        body={'trashed': True},
                        supportsAllDrives=True,
                    ).execute()
                except Exception:
                    logger.debug("Failed to clean up shortcut %s after error", created_shortcut_id, exc_info=True)
            logger.error("Failed to create Google Drive shortcut: %s", str(e))
            return False


class GoogleDriveFile(BaseFile):
    def __init__(self, *args, drive=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.drive = drive

    def get_id(self) -> str:
        return self.get('id', '')

    def get_extension(self) -> str:
        file_path = self.get('name', '')
        ext = os.path.splitext(file_path)[1].lower()
        return ext

    def get_file_hash(self) -> Optional[str]:
        """Return MD5 checksum if available, or None when Drive metadata lacks one."""
        md5 = self.get('md5Checksum') or self.get('md5_hash') or self.get('md5')
        return str(md5) if md5 else None

    def get_name(self, with_extension: bool = True) -> str:
        """Return display name for the Drive file."""
        name = self.get('name', '') or os.path.basename(self.get('webViewLink', '') or '')
        if not with_extension:
            name = os.path.splitext(name)[0]
        return name

    def get_content(self, max_bytes: Optional[int] = BaseFile.DEFAULT_MAX_CONTENT_BYTES) -> Optional[bytes]:
        """Return file content from payload, prefetched buffer, or Drive/SQLite media cache."""
        if max_bytes is not None and max_bytes <= 0:
            return b""

        content = self.get('content')
        if not isinstance(content, (bytes, bytearray)):
            content = self.get('_prefetched_media')

        if not isinstance(content, (bytes, bytearray)):
            file_id = self.get_id()
            if getattr(self, "drive", None) is not None and file_id:
                try:
                    content = self.drive.get_file_media(file_id=file_id)
                except Exception:
                    logger.warning("Failed to get media content for file %s", file_id, exc_info=True)
                    content = None

        if isinstance(content, (bytes, bytearray)):
            if max_bytes is not None:
                return bytes(content[:max_bytes])
            return bytes(content)
        return None

    def get_image(self):
        """Return image as a grayscale numpy array, using cache when available."""
        file_id = self.get_id()
        data = None

        # Try to get media via GoogleService helper (this checks cache first)
        try:
            data = self.drive.get_file_media(file_id=file_id)
        except Exception:
            logger.warning("Failed to get media via helper for file %s", file_id, exc_info=True)
            # If helper fails, fall back to direct API call and cache the result
            # try:
            #     data = self.drive.get_file_service().get_media(fileId=file_id).execute()
            #     try:
            #         # Cache the fetched media (use file_id as cache key)
            #         self.drive.drive_cache.cache_media(file_id, None, data)
            #     except Exception:
            #         logger.debug("Failed to cache media for file %s", file_id, exc_info=True)
            # except Exception as e:
            #     logger.exception("Failed to fetch image %s: %s", file_id, e)
            #     raise

        if not data:
            raise FileNotFoundError(f"Could not fetch image {file_id}")

        img = Image.open(io.BytesIO(data)).convert('L')  # grayscale
        return np.array(img)  # same type as LocalDrive

    def get_path(self) -> str:
        """Return a displayable path/identifier for this file.

        Prefer the webViewLink when present; otherwise return a gdrive://id scheme.
        """
        link = self.get('webViewLink') or self.get('alternateLink') or self.get('webContentLink')
        if link:
            return link
        file_id = self.get('id', '')
        return f"gdrive://{file_id}" if file_id else self.get('name', '')
