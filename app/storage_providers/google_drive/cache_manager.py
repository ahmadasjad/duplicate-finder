"""Cache manager for Google Drive files."""
import sqlite3
import json
import threading
import time
import weakref
from pathlib import Path
import logging
from typing import Optional, Tuple, Union

logger = logging.getLogger(__name__)
CACHE_DIR = '.local/.cache'  # Default cache directory

class DriveCache:
    """Google Drive cache manager with SQLite backend.

    TODO: Make cache expiry configurable instead of hardcoded 24 hours
    TODO: Implement cache invalidation strategy when files are modified
    TODO: Add retry logic and better error handling in delete_file_cache()
    """
    def __init__(self, cache_dir: str = CACHE_DIR):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.cache_dir / "gdrive_cache.db"
        self._local = threading.local()
        self._thread_conns: list = []
        self._conn_lock = threading.Lock()
        self._finalizer = weakref.finalize(
            self,
            self._close_conns_for_current_thread,
            self._thread_conns,
            self._conn_lock,
        )
        self._init_db()

    @staticmethod
    def _close_conns_for_current_thread(thread_conns: list, conn_lock: threading.Lock) -> None:
        current_tid = threading.get_ident()
        with conn_lock:
            remaining = []
            for tid, conn in thread_conns:
                if tid == current_tid:
                    try:
                        conn.close()
                    except Exception:
                        pass
                else:
                    remaining.append((tid, conn))
            thread_conns[:] = remaining

    def _get_connection(self) -> sqlite3.Connection:
        """Return a reusable thread-local SQLite connection."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
            self._local.conn = conn
            with self._conn_lock:
                self._thread_conns.append((threading.get_ident(), conn))
        return conn

    def close(self) -> None:
        """Close the SQLite connection owned by the current thread, if open."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            self._local.conn = None
            with self._conn_lock:
                self._thread_conns[:] = [
                    (tid, c) for tid, c in self._thread_conns if c is not conn
                ]
            conn.close()

    def _close_all_connections(self) -> None:
        """Close all tracked SQLite connections on a best-effort basis."""
        self.close()
        with self._conn_lock:
            for _, conn in self._thread_conns:
                try:
                    conn.close()
                except Exception:
                    pass
            self._thread_conns.clear()
        self._local.conn = None

    def _init_db(self):
        with self._get_connection() as conn:
            # Table for file contents cache
            conn.execute("""
                CREATE TABLE IF NOT EXISTS file_cache (
                    folder_id TEXT,
                    is_recursive INTEGER,
                    files_data TEXT,
                    timestamp INTEGER,
                    PRIMARY KEY (folder_id, is_recursive)
                )
            """)

            # Table for subfolder relationships with JSON storage
            conn.execute("""
                CREATE TABLE IF NOT EXISTS folder_cache (
                    parent_id TEXT PRIMARY KEY,
                    sub_folders TEXT,  -- Stores subfolders data as JSON
                    timestamp INTEGER
                )
            """)

            # Table for individual file details with JSON metadata
            conn.execute("""
                CREATE TABLE IF NOT EXISTS file_details (
                    file_id TEXT PRIMARY KEY,
                    meta_data TEXT NOT NULL,  -- Stores all file metadata as JSON
                    timestamp INTEGER,
                    FOREIGN KEY (file_id) REFERENCES file_cache(folder_id)
                )
            """)

            # Table for media storage
            conn.execute("""
                CREATE TABLE IF NOT EXISTS media_storage (
                    file_id TEXT PRIMARY KEY,
                    media_type TEXT,  -- MIME type of the media (nullable)
                    media_blob BLOB NOT NULL,  -- The actual media content
                    timestamp INTEGER,
                    FOREIGN KEY (file_id) REFERENCES file_details(file_id)
                )
            """)

            # Table for cached pairwise similarity scores between two files.
            # Scoped by (file_a, file_b, config_key) with file fingerprints to prevent stale hits.
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(similarity_cache)").fetchall()
            }
            required_cols = {"file_a", "file_b", "config_key", "fingerprint_a", "fingerprint_b", "similarity", "timestamp"}
            if existing_cols and not required_cols.issubset(existing_cols):
                conn.execute("DROP TABLE similarity_cache")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS similarity_cache (
                    file_a TEXT NOT NULL,
                    file_b TEXT NOT NULL,
                    config_key TEXT NOT NULL DEFAULT '',
                    fingerprint_a TEXT NOT NULL DEFAULT '',
                    fingerprint_b TEXT NOT NULL DEFAULT '',
                    similarity REAL NOT NULL,
                    timestamp INTEGER NOT NULL,
                    PRIMARY KEY (file_a, file_b, config_key)
                )
            """)

    def get_cached_files(self, folder_id: str, recursive: bool, max_age_hours: int = 24):
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT files_data, timestamp FROM file_cache
                WHERE folder_id = ? AND is_recursive = ?
                """,
                (folder_id, int(recursive))
            )
            result = cursor.fetchone()

            if result:
                files_data, timestamp = result
                age_hours = (time.time() - timestamp) / 3600

                if age_hours < max_age_hours:
                    logger.debug(f"Cache hit for folder {folder_id}")
                    return json.loads(files_data)

        return None

    def cache_files(self, folder_id: str, recursive: bool, files: list):
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO file_cache (folder_id, is_recursive, files_data, timestamp)
                VALUES (?, ?, ?, ?)
                """,
                (folder_id, int(recursive), json.dumps(files), int(time.time()))
            )

    def get_cached_subfolders(self, parent_id: str, max_age_hours: int = 24):
        """Get cached subfolders for a parent folder if available and not expired"""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT sub_folders, timestamp
                FROM folder_cache
                WHERE parent_id = ?
                """,
                (parent_id,)
            )
            result = cursor.fetchone()
            logger.debug("result of cached subfolders query: %s", result)

            if result:
                logger.debug("Found cached subfolders for parent ID: %s", parent_id)
                sub_folders, timestamp = result
                age_hours = (time.time() - timestamp) / 3600

                if age_hours < max_age_hours:
                    logger.debug(f"Cache hit for subfolders of {parent_id}")
                    return json.loads(sub_folders)
                else:
                    # Clean up expired entry
                    conn.execute(
                        "DELETE FROM folder_cache WHERE parent_id = ?",
                        (parent_id,)
                    )

        return None

    def cache_subfolders(self, parent_id: str, subfolders: list):
        """Cache subfolder information for a parent folder"""
        logger.debug(f"Caching subfolders for parent ID: {parent_id}")
        current_time = int(time.time())
        # Filter only folder items and prepare them for storage
        folder_data = [
            {
                'id': folder['id'],
                'name': folder['name'],
                'mimeType': folder['mimeType']
            }
            for folder in subfolders
            if folder.get('mimeType') == 'application/vnd.google-apps.folder'
        ]

        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO folder_cache
                (parent_id, sub_folders, timestamp)
                VALUES (?, ?, ?)
                """,
                (parent_id, json.dumps(folder_data), current_time)
            )

    def get_cached_file_details(self, file_id: str, max_age_hours: int = 24) -> Union[dict, None]:
        """Get cached details for a specific file if available and not expired"""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT meta_data, timestamp
                FROM file_details
                WHERE file_id = ?
                """,
                (file_id,)
            )
            result = cursor.fetchone()

            if result:
                meta_data, timestamp = result
                age_hours = (time.time() - timestamp) / 3600

                if age_hours < max_age_hours:
                    logger.debug(f"Cache hit for file {file_id}")
                    return json.loads(meta_data)
                else:
                    # Clean up expired entry
                    conn.execute("DELETE FROM file_details WHERE file_id = ?", (file_id,))
                    conn.execute("DELETE FROM media_storage WHERE file_id = ?", (file_id,))

        return None

    def cache_file_details(self, file_info: dict):
        """Cache details for a single file"""
        if file_info.get('mimeType') != 'application/vnd.google-apps.folder':
            logger.debug("Caching file details for folder: %s",file_info['id'])
            logger.debug("folder name: %s", file_info.get('name', 'Unknown'))
        current_time = int(time.time())
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO file_details (
                    file_id, meta_data, timestamp
                ) VALUES (?, ?, ?)
                """,
                (
                    file_info['id'],
                    json.dumps(file_info),
                    current_time
                )
            )

    @staticmethod
    def _is_media_entry_fresh(
        conn: sqlite3.Connection,
        file_id: str,
        timestamp: int,
        max_age_hours: int,
    ) -> bool:
        """Return True if a media_storage row is still fresh; delete it otherwise."""
        age_hours = (time.time() - timestamp) / 3600
        if age_hours < max_age_hours:
            return True
        conn.execute("DELETE FROM media_storage WHERE file_id = ?", (file_id,))
        return False

    def has_cached_media(self, file_id: str, max_age_hours: int = 24) -> bool:
        """Check whether fresh cached media exists without loading media_blob into RAM."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT timestamp
                FROM media_storage
                WHERE file_id = ?
                """,
                (file_id,)
            )
            result = cursor.fetchone()
            if result and self._is_media_entry_fresh(conn, file_id, result[0], max_age_hours):
                return True
        return False

    def get_cached_media(self, file_id: str, max_age_hours: int = 24) -> Union[bytes, None]:
        """Get cached media content for a specific file if available and not expired"""
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT media_type, media_blob, timestamp
                FROM media_storage
                WHERE file_id = ?
                """,
                (file_id,)
            )
            result = cursor.fetchone()

            if result:
                _media_type, media_blob, timestamp = result
                if self._is_media_entry_fresh(conn, file_id, timestamp, max_age_hours):
                    logger.debug(f"Cache hit for media {file_id}")
                    return media_blob

        return None

    def cache_media(self, file_id: str, media_type: Optional[str], media_content: bytes):
        """
        Cache media content for a file

        Args:
            file_id: The ID of the file
            media_type: The MIME type of the media (can be None)
            media_content: The actual media content as bytes
        """
        current_time = int(time.time())
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO media_storage (
                    file_id, media_type, media_blob, timestamp
                ) VALUES (?, ?, ?, ?)
                """,
                (file_id, media_type, media_content, current_time)
            )

    @staticmethod
    def _normalize_similarity_pair(
        file_a: str,
        file_b: str,
        fingerprint_a: str = "",
        fingerprint_b: str = "",
    ) -> Tuple[str, str, str, str]:
        """Return canonical (file_a, file_b, fingerprint_a, fingerprint_b) ordered by file id."""
        id_a, id_b = str(file_a), str(file_b)
        fp_a, fp_b = str(fingerprint_a or ""), str(fingerprint_b or "")
        if id_a <= id_b:
            return id_a, id_b, fp_a, fp_b
        return id_b, id_a, fp_b, fp_a

    def get_similarity_score(
        self,
        file_a: str,
        file_b: str,
        max_age_hours: int = 24,
        config_key: str = "",
        fingerprint_a: str = "",
        fingerprint_b: str = "",
    ):
        """Retrieve a cached similarity score for a pair of files if valid and not expired.

        Returns:
            float | None
        """
        a, b, fp_a, fp_b = self._normalize_similarity_pair(file_a, file_b, fingerprint_a, fingerprint_b)
        cfg = str(config_key or "")
        try:
            with self._get_connection() as conn:
                cursor = conn.execute(
                    """
                    SELECT similarity, timestamp, fingerprint_a, fingerprint_b
                    FROM similarity_cache
                    WHERE file_a = ? AND file_b = ? AND config_key = ?
                    """,
                    (a, b, cfg),
                )
                result = cursor.fetchone()
                if result:
                    similarity, timestamp, cached_fp_a, cached_fp_b = result
                    is_fresh = (
                        timestamp is not None
                        and ((time.time() - timestamp) / 3600) < max_age_hours
                    )
                    if is_fresh and cached_fp_a == fp_a and cached_fp_b == fp_b:
                        logger.debug("Cache hit for similarity %s-%s (%s)", a, b, cfg)
                        return similarity

                    # Expired, corrupt timestamp, or file modified -> remove entry
                    conn.execute(
                        "DELETE FROM similarity_cache WHERE file_a = ? AND file_b = ? AND config_key = ?",
                        (a, b, cfg),
                    )
        except Exception as e:
            logger.exception("Failed to read similarity cache for %s-%s: %s", a, b, e)
        return None

    def cache_similarity_score(
        self,
        file_a: str,
        file_b: str,
        similarity: float,
        config_key: str = "",
        fingerprint_a: str = "",
        fingerprint_b: str = "",
    ):
        """Store or update a cached similarity score for a pair of files."""
        a, b, fp_a, fp_b = self._normalize_similarity_pair(file_a, file_b, fingerprint_a, fingerprint_b)
        cfg = str(config_key or "")
        current_time = int(time.time())
        try:
            with self._get_connection() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO similarity_cache
                    (file_a, file_b, config_key, fingerprint_a, fingerprint_b, similarity, timestamp)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (a, b, cfg, fp_a, fp_b, float(similarity), current_time),
                )
                logger.debug("Cached similarity for %s-%s (%s) = %s", a, b, cfg, similarity)
        except Exception as e:
            logger.exception("Failed to write similarity cache for %s-%s: %s", a, b, e)

    def delete_file_cache(self, file_id: str):
        """Delete all cached entries related to a single file id.

        This removes rows from `file_details` and `media_storage` for the
        provided file id. We also remove any similarity_cache rows where
        the file participates. Additionally, remove any references to this
        file from folder-scoped `file_cache` entries and remove thumbnail
        media entries (stored with a "_thumb" suffix).

        TODO: This method is complex and could fail silently in some edge cases.
              Consider breaking it into smaller methods and adding better error recovery.
        """
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                # Delete file details and media for the exact file_id
                cursor.execute("DELETE FROM file_details WHERE file_id = ?", (file_id,))
                cursor.execute("DELETE FROM media_storage WHERE file_id = ?", (file_id,))

                # Also delete thumbnail media if present (cached under file_id + "_thumb")
                thumb_id = f"{file_id}_thumb"
                cursor.execute("DELETE FROM media_storage WHERE file_id = ?", (thumb_id,))

                # Remove any similarity cache entries involving this file
                cursor.execute("DELETE FROM similarity_cache WHERE file_a = ? OR file_b = ?", (file_id, file_id))

                # Remove any references to this file from folder-scoped file_cache entries.
                # Each file_cache.files_data is a JSON list of file dicts; remove any items
                # whose 'id' equals the file_id being deleted.
                try:
                    cursor.execute("SELECT folder_id, is_recursive, files_data FROM file_cache")
                    rows = cursor.fetchall()
                    for folder_id, is_recursive, files_data in rows:
                        try:
                            files_list = json.loads(files_data or "[]")
                        except Exception:
                            # If parsing fails, skip this row
                            continue

                        new_list = [f for f in files_list if str(f.get('id')) != str(file_id)]
                        if len(new_list) != len(files_list):
                            # Update the cache row with the filtered list and refresh timestamp
                            cursor.execute(
                                """
                                INSERT OR REPLACE INTO file_cache (folder_id, is_recursive, files_data, timestamp)
                                VALUES (?, ?, ?, ?)
                                """,
                                (folder_id, int(is_recursive), json.dumps(new_list), int(time.time()))
                            )
                except Exception as inner_exc:
                    logger.debug("Failed to prune file_cache entries for %s: %s", file_id, inner_exc, exc_info=True)

                conn.commit()
                logger.debug("Deleted cache entries for file_id=%s (including media, thumbs, similarity and file_cache refs)", file_id)
        except Exception as e:
            logger.exception("Failed to delete cache for file %s: %s", file_id, e)

    def clear_cache(self) -> None:
        """Clear all cached Google Drive metadata, media, and similarity entries."""
        try:
            self._close_all_connections()
            unlinked_all = True
            for suffix in ("", "-journal", "-wal", "-shm"):
                path = Path(f"{self.db_path}{suffix}")
                if path.exists():
                    try:
                        path.unlink()
                    except OSError as unlink_err:
                        logger.warning("Could not unlink %s: %s", path, unlink_err)
                        unlinked_all = False

            if not unlinked_all and self.db_path.exists():
                with self._get_connection() as conn:
                    for table in (
                        "media_storage",
                        "similarity_cache",
                        "file_details",
                        "file_cache",
                        "folder_cache",
                    ):
                        conn.execute(f"DELETE FROM {table}")
                    conn.commit()
            else:
                self._init_db()
            logger.debug("Cleared DriveCache")
        except Exception as e:
            logger.exception("Failed to clear DriveCache: %s", e)
