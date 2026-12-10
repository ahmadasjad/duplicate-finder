import os
import logging
import contextlib
import concurrent.futures
import threading
import urllib.parse
import requests
import asyncio

from typing import Dict, Iterable, List, Optional, Union
import streamlit as st
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from app.utils import format_iso_timestamp, human_readable_size, get_file_extension
from app.config import GDRIVE_DEFAULT_MEDIA_CONCURRENCY

logger = logging.getLogger(__name__)

# credentials_file
# Prefer project-local .local directory (relative to repo root) so behavior is deterministic
# Compute project root relative to this file (../../.. -> project root)
_THIS_DIR = os.path.dirname(__file__)
_PROJECT_ROOT = os.path.abspath(os.path.join(_THIS_DIR, '..', '..', '..'))
_LOCAL_DIR = os.path.join(_PROJECT_ROOT, '.local')

# Ensure directory exists at runtime (best-effort; callers may still need to create it)
try:
    os.makedirs(_LOCAL_DIR, exist_ok=True)
except Exception:
    # If we can't create, fall back to user home .local
    _LOCAL_DIR = os.path.join(os.path.expanduser('~'), '.local')

CREDENTIALS_FILE = os.path.join(_LOCAL_DIR, 'credentials.json')
TOKEN_FILE = os.path.join(_LOCAL_DIR, 'token.json')
SCOPES = [
    'https://www.googleapis.com/auth/drive.readonly',
    'https://www.googleapis.com/auth/drive',
    ]

class GoogleService():
    fresh_media_hit_count = 0
    # Default concurrency can be adjusted via environment variable GDRIVE_DEFAULT_MEDIA_CONCURRENCY
    _DEFAULT_MEDIA_CONCURRENCY = GDRIVE_DEFAULT_MEDIA_CONCURRENCY

    def __init__(self):
        self.authenticated = False
        self.credentials = None
        self.service = None
        self._setup_credentials()
        self.folder_id_to_path = {}  # Cache for folder ID to path mapping
        self.folder_path_to_id = {}  # Cache for folder paths to ID mapping
        # Initialize drive cache for files
        from .cache_manager import DriveCache
        self.drive_cache = DriveCache()
        self.root_folder_id = None  # Will be set after service is built
        self._thread_local = threading.local()
        self._service_lock = threading.Lock()
        self._hit_lock = threading.Lock()
        self._built_with_credentials = False
        self._service_creator_tid = None
        self._oauth_code_verifier: Optional[str] = None

    def _setup_credentials(self):
        """Setup Google Drive API credentials"""
        # Check if credentials are already stored in session state
        creds = getattr(st.session_state, 'gdrive_credentials', None)
        if creds:
            self.credentials = creds
            self.authenticated = True
            self._build_service()

    def _get_thread_local(self) -> threading.local:
        thread_local = getattr(self, "_thread_local", None)
        if thread_local is None:
            thread_local = threading.local()
            self._thread_local = thread_local
        return thread_local

    def _get_service_lock(self) -> threading.Lock:
        lock = getattr(self, "_service_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._service_lock = lock
        return lock

    def _get_hit_lock(self) -> threading.Lock:
        lock = getattr(self, "_hit_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._hit_lock = lock
        return lock

    def _build_service(self):
        """Build Google Drive API service."""
        try:
            from googleapiclient.discovery import build
            if self.credentials:
                service = build('drive', 'v3', credentials=self.credentials)
                self.service = service
                self._built_with_credentials = True
                self._service_creator_tid = threading.get_ident()
                self._get_thread_local().service = service
                return True
        except ImportError:
            return False
        return False

    def _get_thread_service(self):
        """Return a thread-safe Drive API client and synchronization context."""
        if getattr(self, "_built_with_credentials", False) and getattr(self, "credentials", None):
            thread_local = self._get_thread_local()
            thread_service = getattr(thread_local, "service", None)
            if thread_service is None:
                if (
                    threading.get_ident() == getattr(self, "_service_creator_tid", None)
                    and getattr(self, "service", None) is not None
                ):
                    thread_service = self.service
                else:
                    from googleapiclient.discovery import build
                    thread_service = build('drive', 'v3', credentials=self.credentials)
                thread_local.service = thread_service
            return thread_service, contextlib.nullcontext()
        return getattr(self, "service", None), self._get_service_lock()

    @staticmethod
    def _extract_auth_code(raw_code: str) -> str:
        """Normalize a pasted OAuth authorization code or redirect URL."""
        code = (raw_code or "").strip()
        if code.startswith(("http://", "https://")):
            parsed = urllib.parse.urlparse(code)
            query_codes = urllib.parse.parse_qs(parsed.query).get("code")
            if query_codes:
                code = query_codes[0]
        if "%" in code:
            code = urllib.parse.unquote(code)
        return code

    def generate_auth_url(self):
        """Generate authentication URL for user to visit"""
        try:
            if not os.path.exists(CREDENTIALS_FILE):
                return None, "credentials.json file not found"

            # Enable PKCE explicitly and persist code_verifier across Streamlit reruns
            flow = InstalledAppFlow.from_client_secrets_file(
                CREDENTIALS_FILE,
                SCOPES,
                autogenerate_code_verifier=True,
            )
            flow.redirect_uri = 'urn:ietf:wg:oauth:2.0:oob'  # For manual copy-paste flow

            auth_url, _ = flow.authorization_url(prompt='select_account consent')
            code_verifier = getattr(flow, 'code_verifier', None)
            self._oauth_code_verifier = code_verifier
            try:
                st.session_state.gdrive_code_verifier = code_verifier
                st.session_state.gdrive_auth_url = auth_url
            except Exception:
                pass
            return auth_url, None

        except Exception as e:
            return None, str(e)

    def exchange_code_for_token(self, auth_code):
        """Exchange authorization code for access token"""
        try:
            normalized_code = self._extract_auth_code(auth_code)
            code_verifier = getattr(self, "_oauth_code_verifier", None)
            if code_verifier is None:
                try:
                    code_verifier = getattr(st.session_state, "gdrive_code_verifier", None)
                except Exception:
                    code_verifier = None

            # Reuse the PKCE code_verifier generated with the authorization URL
            flow = InstalledAppFlow.from_client_secrets_file(
                CREDENTIALS_FILE,
                SCOPES,
                code_verifier=code_verifier,
                autogenerate_code_verifier=False,
            )
            flow.redirect_uri = 'urn:ietf:wg:oauth:2.0:oob'

            # Exchange code for token
            flow.fetch_token(code=normalized_code)
            creds = flow.credentials

            # Save token
            with open(TOKEN_FILE, 'w', encoding='utf-8') as token:
                token.write(creds.to_json())

            # Update instance and clear temporary OAuth flow state
            self.credentials = creds
            self._oauth_code_verifier = None
            try:
                st.session_state.gdrive_credentials = creds
                st.session_state.gdrive_code_verifier = None
                st.session_state.gdrive_auth_url = None
                st.session_state.is_authenticated = True
            except Exception:
                pass

            if self._build_service():
                self.authenticated = True
                return True, None
            return False, "Failed to build Google Drive service"

        except Exception as e:
            error_message = str(e)
            logger.error("Google Drive OAuth token exchange failed: %s", error_message)

            # Handle common OAuth errors with helpful messages
            if "access_denied" in error_message:
                return False, """
🚫 **Access Denied - OAuth Consent Screen Issue**

This error usually means your app is in testing mode and you need to add your email as a test user:

**Fix Steps:**
1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Select your project 'duplicate-file-finder-464317'
3. Go to APIs & Services → OAuth consent screen
4. Scroll to "Test users" section
5. Click "+ ADD USERS"
6. Add your email address
7. Click Save and try again

**Alternative:** You can also publish your OAuth consent screen to make it available to all users.
"""
            if "invalid_grant" in error_message:
                if "verifier" in error_message.lower():
                    return False, (
                        "🔑 **Invalid Grant - PKCE Code Verifier Mismatch**\n\n"
                        "The authorization session changed before the code was exchanged.\n\n"
                        f"**Details:** {error_message}\n\n"
                        "**Fix:** Click **Generate New Link** (or **Back**) and authenticate with the new link."
                    )
                return False, (
                    "⏰ **Invalid Grant - Code Expired or Rejected**\n\n"
                    "The authorization code has expired, was already used, or did not match the current request.\n\n"
                    f"**Details:** {error_message}\n\n"
                    "**Fix:** Click **Generate New Link** (or **Back**) to get a new authorization code."
                )
            if "invalid_request" in error_message:
                return False, (
                    "📝 **Invalid Request - Code Format Issue**\n\n"
                    "The authorization code format is incorrect.\n\n"
                    f"**Details:** {error_message}\n\n"
                    "**Fix:** Make sure you copied the complete authorization code from Google."
                )

            return False, f"Authentication error: {error_message}"

    def authenticate(self) -> bool:
        """Check authentication status and return True if authenticated"""

        # If already authenticated, return True
        if self.authenticated and self.service:
            logger.debug("Already authenticated with Google Drive")
            return True

        # Check for credentials file
        logger.debug("Checking Google Drive credentials in file: %s", CREDENTIALS_FILE)
        if not os.path.exists(CREDENTIALS_FILE):
            logger.error("Google Drive credentials file not found: %s", CREDENTIALS_FILE)
            return False  # Setup required

        creds = None

        # Load existing token
        if os.path.exists(TOKEN_FILE):
            creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

        # Check if credentials are valid
        if creds and creds.valid:
            # Save credentials and build service
            self.credentials = creds
            st.session_state.gdrive_credentials = creds

            if self._build_service():
                self.authenticated = True
                return True

        # Try to refresh expired credentials
        if creds and creds.expired and creds.refresh_token:
            logger.debug("Refreshing expired Google Drive credentials")
            try:
                creds.refresh(Request())
                self.credentials = creds
                st.session_state.gdrive_credentials = creds

                # Save refreshed token
                with open(TOKEN_FILE, 'w') as token:
                    token.write(creds.to_json())

                if self._build_service():
                    self.authenticated = True
                    return True
            except Exception as e:
                logger.error("Failed to refresh Google Drive credentials: %s", e)
                if os.path.exists(TOKEN_FILE):
                    try:
                        os.remove(TOKEN_FILE)
                        logger.warning("Deleted invalid token file: %s", TOKEN_FILE)
                    except Exception as delete_error:
                        logger.error("Failed to delete token file: %s", delete_error)

        logger.debug("Google Drive authentication failed")
        return False  # Not authenticated

    def is_user_authenticated(self):
        return self.authenticated

    def disconnect(self, *, start_auth_flow: bool = True) -> None:
        """Disconnect the active Google Drive account and clear cached account state."""
        # Unmount rclone mount if active so the old account isn't left mounted
        try:
            from . import mount_manager

            status = mount_manager.get_mount_status()
            if isinstance(status, dict) and status.get("mounted"):
                mount_manager.unmount_google_drive()
        except Exception:
            logger.debug("Mount cleanup skipped/failed while switching Google Drive account", exc_info=True)

        # Remove saved OAuth token so the next rerun doesn't auto-reauthenticate the old account
        try:
            if os.path.exists(TOKEN_FILE):
                os.remove(TOKEN_FILE)
        except Exception as exc:
            logger.warning("Failed to remove token file %s: %s", TOKEN_FILE, exc)

        # Clear Drive cache so cached 'root' folders/files never leak across Google accounts
        drive_cache = getattr(self, "drive_cache", None)
        if drive_cache is not None and hasattr(drive_cache, "clear_cache"):
            drive_cache.clear_cache()

        # Reset service state
        self.authenticated = False
        self.credentials = None
        self.service = None
        self._built_with_credentials = False
        self._service_creator_tid = None
        self._oauth_code_verifier = None
        thread_local = getattr(self, "_thread_local", None)
        if thread_local is not None:
            thread_local.service = None
        if hasattr(self, "folder_id_to_path") and isinstance(self.folder_id_to_path, dict):
            self.folder_id_to_path.clear()
        if hasattr(self, "folder_path_to_id") and isinstance(self.folder_path_to_id, dict):
            self.folder_path_to_id.clear()
        self.root_folder_id = None

        # Clear Streamlit session state for auth and previous account scan results
        try:
            if hasattr(st, "session_state") and st.session_state is not None:
                for key in ("gdrive_credentials", "gdrive_auth_code"):
                    try:
                        if key in st.session_state:
                            del st.session_state[key]
                    except TypeError:
                        pass
                st.session_state.gdrive_credentials = None
                st.session_state.is_authenticated = False
                st.session_state.gdrive_mounted = False
                st.session_state.gdrive_auth_url = None
                st.session_state.gdrive_code_verifier = None
                st.session_state.gdrive_auth_flow = bool(start_auth_flow)
                st.session_state.duplicates = None
                st.session_state.page = 0
        except Exception:
            logger.debug("Session state reset skipped while disconnecting Google Drive", exc_info=True)

    def get_file_service(self):
        logger.debug("Getting Google Drive file service")
        service, _ = self._get_thread_service()
        return service.files() if service else None

    def _media_cache_key(self, file_id: str, is_thumbnail: bool) -> str:
        suffix = "_thumb" if is_thumbnail else ""
        return f"{file_id}{suffix}"

    def _get_cached_media(self, cache_key: str) -> Optional[bytes]:
        return self.drive_cache.get_cached_media(cache_key)

    def _cache_media(self, cache_key: str, media_type: Optional[str], media_content: bytes) -> None:
        self.drive_cache.cache_media(cache_key, media_type, media_content)

    def _download_file_media(self, file_id: str, is_thumbnail: bool) -> Optional[bytes]:
        service, service_guard = self._get_thread_service()
        if not service:
            logger.error("Google Drive service is not initialized.")
            return None

        MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB limit

        try:
            # Try thumbnail URL first for thumbnails
            if is_thumbnail:
                try:
                    thumbnail_url = f"https://drive.google.com/thumbnail?id={file_id}&sz=w250"
                    # Create a dedicated session per thumbnail attempt to avoid SSL context reuse
                    with requests.Session() as session:
                        with session.get(thumbnail_url, timeout=15, stream=True) as response:
                            if response.status_code == 200:
                                content_type = (
                                    (response.headers.get('content-type') or '')
                                    .split(';', 1)[0]
                                    .strip()
                                    .lower()
                                )
                                if not content_type.startswith('image/'):
                                    logger.debug(
                                        "Ignoring non-image thumbnail response (%s) for %s; falling back to service",
                                        content_type or "unknown",
                                        file_id,
                                    )
                                else:
                                    # Check content length if available
                                    content_length = response.headers.get('content-length')
                                    if content_length and int(content_length) > MAX_FILE_SIZE:
                                        logger.warning(f"File {file_id} too large: {content_length} bytes")
                                        return None

                                    # Read in chunks to avoid memory issues
                                    chunks = []
                                    total_size = 0
                                    for chunk in response.iter_content(chunk_size=8192):
                                        total_size += len(chunk)
                                        if total_size > MAX_FILE_SIZE:
                                            logger.warning(f"File {file_id} exceeded size limit while streaming")
                                            return None
                                        chunks.append(chunk)

                                    if chunks:
                                        return b''.join(chunks)
                except (requests.Timeout, requests.RequestException) as e:
                    logger.debug("Failed to get thumbnail via URL, falling back to service: %s", e)

            # Use service.files().get_media() for both full media and thumbnail fallback
            try:
                # Check file size from cache first, then API if not available
                file_size = None
                cached_metadata = self.drive_cache.get_cached_file_details(file_id)

                if cached_metadata and 'size' in cached_metadata:
                    file_size = int(cached_metadata['size'])
                    logger.debug(f"Using cached size for file {file_id}: {file_size} bytes")
                else:
                    # Get file metadata from API to check size
                    with service_guard:
                        file_metadata = service.files().get(fileId=file_id, fields="size,id,name,mimeType").execute()
                    if file_metadata:
                        # Cache the metadata for future use
                        self.drive_cache.cache_file_details(file_metadata)
                        if 'size' in file_metadata:
                            file_size = int(file_metadata['size'])

                if file_size and file_size > MAX_FILE_SIZE:
                    logger.warning(f"File {file_id} too large: {file_size} bytes")
                    return None

                # Download the file with size limit
                with service_guard:
                    request = service.files().get_media(fileId=file_id)
                    response = request.execute()

                if isinstance(response, bytes) and len(response) <= MAX_FILE_SIZE:
                    return response
                else:
                    logger.warning(f"File {file_id} response invalid or too large")
                    return None

            except Exception as e:
                logger.error(f"Service download failed for {file_id}: {str(e)}")
                return None

        except Exception as exc:
            logger.error(
                "Failed to get %s for file %s: %s",
                "thumbnail" if is_thumbnail else "media",
                file_id,
                exc
            )
            return None

    def _download_and_store_media(
        self,
        file_id: str,
        cache_key: str,
        is_thumbnail: bool,
        media_type: Optional[str] = None,
    ) -> Optional[bytes]:
        media_content = self._download_file_media(file_id, is_thumbnail)
        if media_content is not None:
            self._cache_media(cache_key, media_type, media_content)
            with self._get_hit_lock():
                type(self).fresh_media_hit_count += 1
                hit_count = type(self).fresh_media_hit_count
            logger.debug("Total fresh media hits: %d", hit_count)
        return media_content

    def _fetch_and_cache_media(
        self,
        file_id: str,
        is_thumbnail: bool,
        media_type: Optional[str] = None,
    ) -> Optional[bytes]:
        cache_key = self._media_cache_key(file_id, is_thumbnail)
        cached_media = self._get_cached_media(cache_key)
        if cached_media is not None:
            return cached_media

        return self._download_and_store_media(
            file_id, cache_key, is_thumbnail, media_type=media_type
        )

    def _ensure_media_cached(
        self,
        file_id: str,
        is_thumbnail: bool,
        media_type: Optional[str] = None,
    ) -> bool:
        """Download and cache media only when missing, without returning payload bytes."""
        cache_key = self._media_cache_key(file_id, is_thumbnail)
        if self.drive_cache.has_cached_media(cache_key):
            return True
        return (
            self._download_and_store_media(
                file_id, cache_key, is_thumbnail, media_type=media_type
            )
            is not None
        )

    async def prefetch_media(
        self,
        file_ids: Iterable[str],
        *,
        is_thumbnail: bool = False,
        concurrency: Optional[int] = None,
        progress_callback=None,
        cache_only: bool = False,
        mime_types: Optional[Dict[str, Optional[str]]] = None,
    ) -> Dict[str, Optional[bytes]]:
        MAX_RETRIES = 3

        unique_ids: List[str] = []
        seen = set()
        for raw_id in file_ids or []:
            if not raw_id:
                continue
            if raw_id in seen:
                continue
            seen.add(raw_id)
            unique_ids.append(raw_id)

        if not unique_ids:
            return {}

        results: Dict[str, Optional[bytes]] = {}
        uncached: List[str] = []

        # Check cache first
        for file_id in unique_ids:
            cache_key = self._media_cache_key(file_id, is_thumbnail)
            if cache_only:
                if not self.drive_cache.has_cached_media(cache_key):
                    uncached.append(file_id)
            else:
                cached = self._get_cached_media(cache_key)
                if cached is not None:
                    results[file_id] = cached
                else:
                    uncached.append(file_id)

        if not uncached:
            return results

        raw_concurrency = concurrency if concurrency is not None else self._DEFAULT_MEDIA_CONCURRENCY
        try:
            parsed_concurrency = int(raw_concurrency)
        except (TypeError, ValueError):
            parsed_concurrency = 1
        effective_concurrency = max(1, min(parsed_concurrency, len(uncached), 32))

        total_files = len(uncached)
        completed = 0
        loop = asyncio.get_running_loop()
        worker = self._ensure_media_cached if cache_only else self._fetch_and_cache_media
        caller_tid = threading.get_ident()
        semaphore = asyncio.Semaphore(effective_concurrency)

        def _run_media_worker(fid: str, thumb: bool, mtype: Optional[str]):
            try:
                return worker(fid, thumb, mtype)
            finally:
                if threading.get_ident() != caller_tid and hasattr(self.drive_cache, "close"):
                    try:
                        self.drive_cache.close()
                    except Exception:
                        pass

        async def _fetch_one(file_id: str, executor: concurrent.futures.ThreadPoolExecutor):
            nonlocal completed
            media_type = mime_types.get(file_id) if mime_types else None
            async with semaphore:
                try:
                    outcome = await loop.run_in_executor(
                        executor,
                        _run_media_worker,
                        file_id,
                        is_thumbnail,
                        media_type,
                    )

                    retries = 0
                    while retries < MAX_RETRIES and ((not outcome) if cache_only else (outcome is None)):
                        logger.debug("Retrying fetch for file %s (attempt %d)", file_id, retries + 1)
                        await asyncio.sleep(1)
                        outcome = await loop.run_in_executor(
                            executor,
                            _run_media_worker,
                            file_id,
                            is_thumbnail,
                            media_type,
                        )
                        retries += 1

                    if cache_only:
                        if not outcome:
                            logger.debug("Failed to fetch media for file %s after %d retries", file_id, MAX_RETRIES)
                    else:
                        results[file_id] = outcome  # type: ignore[assignment]
                        if outcome is None:
                            logger.debug("Failed to fetch media for file %s after %d retries", file_id, MAX_RETRIES)

                except Exception as exc:
                    logger.warning(
                        "Error fetching %s for file %s: %s",
                        "thumbnail" if is_thumbnail else "media",
                        file_id,
                        exc,
                    )
                    if not cache_only:
                        results[file_id] = None
                finally:
                    completed += 1
                    if progress_callback:
                        progress_callback(completed / total_files, f"Fetched media {completed}/{total_files}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=effective_concurrency) as executor:
            await asyncio.gather(*(_fetch_one(file_id, executor) for file_id in uncached))

        return results

    async def get_files(self, parent_folder_id: str, *, per_page: int = 100, page_token=None) -> tuple:
        return await self.get_files_and_folders(
            parent_folder_id, per_page=per_page, page_token=page_token,
            query="not mimeType='application/vnd.google-apps.folder'"
        )

    async def get_folders(self, parent_folder_id: str, *, per_page: int = 100, page_token=None) -> tuple:
        return await self.get_files_and_folders(
            parent_folder_id, per_page=per_page, page_token=page_token,
            query="mimeType='application/vnd.google-apps.folder'"
        )

    async def get_files_and_folders(self, parent_folder_id: str, *, per_page: int = 100, page_token=None, query=None) -> tuple:
        try:
            query_internal = f"'{parent_folder_id}' in parents and trashed=false"

            # Exclude Google Workspace files (Docs, Sheets, Slides, etc.)
            excluded_mimes = [
                'application/vnd.google-apps.shortcut',
                'application/vnd.google-apps.document',
                'application/vnd.google-apps.spreadsheet',
                'application/vnd.google-apps.presentation',
                # 'application/vnd.google-apps.folder',
                'application/vnd.google-apps.form',
                'application/vnd.google-apps.drawing',
                'application/vnd.google-apps.site'
            ]

            for mime in excluded_mimes:
                query_internal += f" and not mimeType='{mime}'"

            if query:
                query_internal += f" and {query}"

            results = self.get_file_service().list(
                q=query_internal,
                pageSize=per_page,
                pageToken=page_token,
                fields="nextPageToken,files(id,name,size,mimeType,md5Checksum,parents,webViewLink,createdTime,modifiedTime)"
            ).execute()

            return results.get('files', []), results.get('nextPageToken')
        except Exception as e:
            st.error(f"Error fetching files: {e}")
            return [], None

    async def get_files_recursive(self, parent_folder_id: str, *, visited_folders=None):
        """Recursively get files from Google Drive folder and all subfolders"""
        logger.debug("Scanning folder_id: %s", parent_folder_id)

        if visited_folders is None:
            visited_folders = set()

        # Prevent infinite loops
        if parent_folder_id in visited_folders:
            return []

        visited_folders.add(parent_folder_id)
        all_files = []
        all_subfolders = []
        try:
            # Try to get subfolders from cache first
            cached_subfolders = self.drive_cache.get_cached_subfolders(parent_folder_id)
            cached_files = self.drive_cache.get_cached_files(parent_folder_id, recursive=False)

            if cached_files is not None or cached_subfolders is not None: # use cache if available
                logger.debug(f"Using cached files or subfolders for {parent_folder_id}")
                if cached_files:
                    all_files.extend(cached_files)
                if cached_subfolders:
                    all_subfolders.extend(cached_subfolders)
            else: # use API if cache is not available
                logger.debug(f"No cache found for {parent_folder_id}, fetching from API")

                # Get both files and folders from API
                page_token = None
                while True:
                    files_and_folders, page_token = await self.get_files_and_folders(parent_folder_id, page_token=page_token)
                    logger.debug("files_and_folders: %s", files_and_folders)
                    files = [f for f in files_and_folders if f.get('mimeType') != 'application/vnd.google-apps.folder']
                    subfolders = [f for f in files_and_folders if f.get('mimeType') == 'application/vnd.google-apps.folder']
                    all_files.extend(files)
                    all_subfolders.extend(subfolders)

                    logger.debug("Only files: %s", all_files)
                    logger.debug("Subfolders: %s", all_subfolders)

                    if not page_token:
                        break

                # Cache both subfolders and files for future use
                self.drive_cache.cache_subfolders(parent_folder_id, all_subfolders)
                self.drive_cache.cache_files(parent_folder_id, recursive=False, files=all_files)

            # Get subfolders and recursively scan them
            for subfolder in all_subfolders:
                subfolder_files = await self.get_files_recursive(subfolder['id'], visited_folders=visited_folders.copy())
                all_files.extend(subfolder_files)

        except Exception as e:
            st.warning(f"Error scanning folder {parent_folder_id}: {e}")

        return all_files

    def get_file_info(self, file:dict) -> dict:
        file_id = file['id']
        return self.get_file_detail(file_id)

    def get_file_detail(self, file_id: str) -> dict:
        """Retrieve file info from Google Drive by file ID"""
        if not self.service:
            logger.error("Google Drive service is not initialized.")
            return {}

        try:
            # Try to get from cache first
            cached_info = self.drive_cache.get_cached_file_details(file_id)
            if cached_info:
                file = get_enriched_file_info(cached_info)
            else:
                # Not in cache, fetch from API
                file = self.service.files().get(fileId=file_id, fields='*').execute()
                # Cache the result
                self.drive_cache.cache_file_details(file)
            return get_enriched_file_info(file)
        except Exception as e:
            logger.error("Failed to retrieve file info: %s", e)
            return {}

    def get_folder_info(self, folder_id: str) -> dict:
        return self.get_folder_detail(folder_id)

    def get_folder_detail(self, folder_id: str) -> dict:
        return self.get_file_info({'id':folder_id})

    def get_folder_id_from_path(self, folder_path: str):
        folder_path = folder_path.strip().strip('/')

        try:
            return self.folder_path_to_id[folder_path]
        except KeyError:
            pass

        parent_id = 'root'  # Start from "My Drive"
        if folder_path in ('My Drive', 'root'):
            self.folder_path_to_id[folder_path] = parent_id
            return parent_id

        if folder_path.startswith('My Drive'):
            folder_path = folder_path[9:] # Delete "My Drive/" prefix
        parts = folder_path.split('/')

        current_path = parts[0] if parts else 'My Drive'
        self.folder_path_to_id[current_path] = parent_id
        for part in parts:
            query = f"'{parent_id}' in parents and name = '{part}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            results = self.get_file_service().list(q=query, spaces='drive', fields="files(id, name)").execute()
            items = results.get('files', [])
            if not items:
                raise FileNotFoundError(f"Folder '{part}' not found in path.")

            parent_id = items[0]['id']  # Go one level deeper

            # Build up the current path as we go
            current_path = f"{current_path}/{part}"

            self.folder_path_to_id[current_path] = parent_id

        return parent_id

    def get_root_folder_id(self):
        if self.root_folder_id:
            return self.root_folder_id

        import time
        time.sleep(1)  # Give some time for the service to initialize
        file = self.get_file_service().get(fileId='root', fields='id').execute()
        logger.debug("Root folder ID from API: %s", file)
        root_id = file['id']
        self.root_folder_id = root_id
        return root_id

    def is_root_folder_id(self, folder_id: str):
        """Check if the given folder ID is the root folder ID"""
        return folder_id == 'root' or folder_id == self.get_root_folder_id()

    def get_folder_name_from_id(self, folder_id: str) -> tuple[Union[str, None], Union[str, None]]:
        if self.is_root_folder_id(folder_id):
            return 'My Drive', None

        file = self.get_folder_info(folder_id)
        return file.get('name'), file.get('parents', [None])[0]

    def get_folder_path_from_id(self, folder_id):
        """Get folder path from Google Drive folder ID"""
        try:
            return self.folder_id_to_path[folder_id]
        except KeyError:
            pass

        if self.is_root_folder_id(folder_id):
            self.folder_id_to_path[folder_id] = 'My Drive' # for future hits
            return 'My Drive'

        folder_name, parent_id = self.get_folder_name_from_id(folder_id)
        full_path = self.get_folder_path_from_id(parent_id) + '/' + folder_name
        self.folder_id_to_path[folder_id] = full_path # for future hits
        return full_path

    def get_file_media(self, file_id: str, is_thumbnail: bool = False) -> Union[bytes, None]:
        """
        Get media content for a file, either from cache or by downloading.

        Args:
            file_id: The ID of the Google Drive file
            is_thumbnail: If True, fetch/cache thumbnail instead of full media
        """
        return self._fetch_and_cache_media(file_id, is_thumbnail)



def extract_file_id_and_name(file: dict) -> tuple[str, str]:
    """Extract file ID and name from Google Drive file dictionary"""
    return str(file.get('id')), str(file.get('name', 'Unknown'))


def extract_time_info(file_info: dict) -> tuple[str, str]:
    """Extract and format creation and modification times from file info"""
    logger.debug("Extracting time info from file:")
    logger.debug(file_info)
    created_time = file_info.get('createdTime', '')
    modified_time = file_info.get('modifiedTime', '')

    created_formatted = format_iso_timestamp(created_time) if created_time else 'Unknown'
    modified_formatted = format_iso_timestamp(modified_time) if modified_time else 'Unknown'

    return created_formatted, modified_formatted


def get_enriched_file_info(file: dict) -> dict:
    """Create a standardized file info dictionary from Google Drive file info"""
    # Extract timestamps
    created_formatted, modified_formatted = extract_time_info(file)

    # Get file size
    size_bytes = int(file.get('size', 0))

    enriched_info = {
        'name': file.get('name', 'Unknown'),
        'size': size_bytes,
        'size_formatted': human_readable_size(size_bytes),
        'extension': get_file_extension(file.get('name', '')),
        'path': file.get('webViewLink', file.get('id', '')),
        'mime_type': file.get('mimeType', ''),
        'created': created_formatted,
        'modified': modified_formatted,
        'source': 'Google Drive'
    }
    enriched_info.update(file)

    return enriched_info
