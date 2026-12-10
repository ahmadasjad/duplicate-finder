"""
Configuration settings for different storage providers
"""
import os
import math
import logging
from typing import Optional
from dotenv import load_dotenv

# Load environment variables from .env file
def load_config():
    load_dotenv()

# Initialize config
load_config()

# Storage provider configurations
STORAGE_PROVIDERS_CONFIG = {
    "Local File System": {
        "enabled": True,
        "requires_auth": False,
        "description": "Scan files on your local computer",
        "features": ["full_preview", "deletion", "advanced_filters"]
    },
    "Google Drive": {
        "enabled": True,  # Enable to show in dropdown
        "requires_auth": True,
        "description": "Scan files in your Google Drive",
        "features": ["basic_preview", "deletion"],
        "auth_scopes": ["https://www.googleapis.com/auth/drive.readonly"]
    },
    "OneDrive": {
        "enabled": False,  # Disabled: Implementation not complete (Coming Soon)
        "requires_auth": True,
        "description": "Scan files in your OneDrive (Coming Soon)",
        "features": ["basic_preview", "deletion"],
        "auth_scopes": ["Files.ReadWrite.All"]
    },
    "Dropbox": {
        "enabled": False,  # Disabled: Implementation not complete (Coming Soon)
        "requires_auth": True,
        "description": "Scan files in your Dropbox (Coming Soon)",
        "features": ["basic_preview", "deletion"]
    }
}

# File type configurations
SUPPORTED_PREVIEW_TYPES = {
    "images": [".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff"],
    "documents": [".pdf", ".txt", ".md"],
    "videos": [".mp4", ".avi", ".mov", ".mkv"],  # For future implementation
    "audio": [".mp3", ".wav", ".flac"]  # For future implementation
}

# Maximum file sizes for preview (in MB)
MAX_PREVIEW_SIZE = {
    "images": 50,
    "documents": 100,
    "videos": 500,
    "audio": 100
}

# Environment variables with defaults
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO") # INFO, DEBUG, WARNING, ERROR, CRITICAL

# Google Drive related runtime defaults (can be overridden via environment variables)
# - GDRIVE_SCAN_MEDIA_PREFETCH_PROGRESS_PORTION: fraction of overall progress bar
#   allocated to media prefetch stage during a scan (float between 0.0 and 1.0)
# - GDRIVE_DEFAULT_MEDIA_CONCURRENCY: default concurrency for media downloads
def _get_float_env(
    name: str,
    default: float,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
) -> float:
    try:
        val = float(os.getenv(name, str(default)))
        if not math.isfinite(val):
            return default
        if min_value is not None:
            val = max(min_value, val)
        if max_value is not None:
            val = min(max_value, val)
        return val
    except Exception:
        return default

def _get_int_env(name: str, default: int) -> int:
    try:
        val = int(os.getenv(name, str(default)))
        return max(1, val)
    except Exception:
        return default

# Fraction (0.0 - 1.0) of overall progress reserved for media prefetch during scans
GDRIVE_SCAN_MEDIA_PREFETCH_PROGRESS_PORTION = _get_float_env(
    "GDRIVE_SCAN_MEDIA_PREFETCH_PROGRESS_PORTION",
    0.2,
    min_value=0.0,
    max_value=1.0,
)

# Default concurrency for media fetches (prefetch / thumbnail downloads) for Google Drive
GDRIVE_DEFAULT_MEDIA_CONCURRENCY = _get_int_env(
    "GDRIVE_DEFAULT_MEDIA_CONCURRENCY",
    16,
)

# Memory management settings for Google Drive prefetch operations
GDRIVE_PREFETCH_BATCH_SIZE = _get_int_env(
    "GDRIVE_PREFETCH_BATCH_SIZE",
    10,  # Process 10 files at a time by default
)

GDRIVE_PREFETCH_MAX_MEMORY_MB = _get_int_env(
    "GDRIVE_PREFETCH_MAX_MEMORY_MB",
    500,  # 500MB maximum memory usage by default
)

# Rclone / Google Drive mount configuration (environment-overridable)
# Enable/disable mounted filesystem mode
GDRIVE_MOUNT_ENABLED = os.getenv("GDRIVE_MOUNT_ENABLED", "false").lower() in ("1", "true", "yes")
GDRIVE_MOUNT_PATH = os.getenv("GDRIVE_MOUNT_PATH", "/mnt/gdrive")
GDRIVE_RCLONE_REMOTE = os.getenv("GDRIVE_RCLONE_REMOTE", "gdrive")
GDRIVE_VFS_CACHE_MODE = os.getenv("GDRIVE_VFS_CACHE_MODE", "writes")
GDRIVE_VFS_CACHE_MAX_SIZE = os.getenv("GDRIVE_VFS_CACHE_MAX_SIZE", "1G")
GDRIVE_VFS_READ_CHUNK_SIZE = os.getenv("GDRIVE_VFS_READ_CHUNK_SIZE", "128M")
GDRIVE_DIR_CACHE_TIME = os.getenv("GDRIVE_DIR_CACHE_TIME", "5m")
GDRIVE_POLL_INTERVAL = os.getenv("GDRIVE_POLL_INTERVAL", "15s")
RCLONE_CONFIG_FILE = os.getenv("RCLONE_CONFIG_FILE", os.path.expanduser("~/.config/rclone/rclone.conf"))
RCLONE_BIN = os.getenv("RCLONE_BIN", "rclone")
