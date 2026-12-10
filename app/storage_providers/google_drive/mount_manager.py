"""
Mount manager for Google Drive using rclone.

Responsibilities:
- mount_google_drive(): start rclone mount (background) and verify mount
- unmount_google_drive(): unmount and stop rclone process
- is_mounted(): check mountpoint
- get_mount_status(): return simple status dict

Notes:
- This implementation expects an rclone remote already configured (env GDRIVE_RCLONE_REMOTE).
- Mounting is only allowed if token.json exists (basic auth gate).
- Uses /tmp/rclone_gdrive.pid to persist the subprocess PID within the container lifetime.
"""
from __future__ import annotations

import os
import time
import shlex
import shutil
import signal
import logging
import subprocess
from typing import Callable, Dict, Optional

from .google_utils import TOKEN_FILE

logger = logging.getLogger(__name__)

# Environment-configurable defaults
RCLONE_REMOTE = os.getenv("GDRIVE_RCLONE_REMOTE", "gdrive")
MOUNT_PATH = os.getenv("GDRIVE_MOUNT_PATH", "/mnt/gdrive")
VFS_CACHE_MODE = os.getenv("GDRIVE_VFS_CACHE_MODE", "writes")
VFS_CACHE_MAX_SIZE = os.getenv("GDRIVE_VFS_CACHE_MAX_SIZE", "1G")
VFS_READ_CHUNK_SIZE = os.getenv("GDRIVE_VFS_READ_CHUNK_SIZE", "128M")
DIR_CACHE_TIME = os.getenv("GDRIVE_DIR_CACHE_TIME", "5m")
POLL_INTERVAL = os.getenv("GDRIVE_POLL_INTERVAL", "15s")
ALLOW_OTHER = os.getenv("GDRIVE_ALLOW_OTHER", "true").lower() in ("1", "true", "yes")
READ_ONLY = os.getenv("GDRIVE_MOUNT_READONLY", "false").lower() in ("1", "true", "yes")
RCLONE_LOG = os.getenv("RCLONE_MOUNT_LOG", "/var/log/rclone-mount.log")
PID_FILE = os.getenv("RCLONE_PID_FILE", "/tmp/rclone_gdrive.pid")
RCLONE_BIN = os.getenv("RCLONE_BIN", "rclone")
_LAST_MOUNT_ERROR: Optional[str] = None


def get_last_mount_error() -> Optional[str]:
    """Return the most recent mount failure message, if any."""
    return _LAST_MOUNT_ERROR


def _resolve_log_path() -> str:
    """Return a writable log path for rclone mount output."""
    candidates = [RCLONE_LOG, "/tmp/rclone-mount.log"]
    for path in candidates:
        try:
            log_dir = os.path.dirname(path)
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            with open(path, "a", encoding="utf-8"):
                pass
            return path
        except OSError:
            continue
    return RCLONE_LOG


def _read_recent_rclone_log(log_path: str, max_lines: int = 8) -> str:
    """Return the last few non-empty lines from the rclone mount log."""
    try:
        if not os.path.exists(log_path):
            return ""
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = [line.strip() for line in f.readlines() if line.strip()]
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def _pid_write(pid: int) -> None:
    try:
        with open(PID_FILE, "w") as f:
            f.write(str(pid))
    except Exception as exc:
        logger.debug("Failed to write pid file: %s", exc)


def _pid_read() -> Optional[int]:
    try:
        if not os.path.exists(PID_FILE):
            return None
        with open(PID_FILE, "r") as f:
            return int(f.read().strip())
    except Exception:
        return None


def _pid_clear() -> None:
    try:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)
    except Exception as exc:
        logger.debug("Failed to clear pid file: %s", exc)


def is_authenticated() -> bool:
    """Basic gate: require token file to exist before allowing mount."""
    try:
        return os.path.exists(TOKEN_FILE)
    except Exception:
        return False


def is_mounted(path: str = MOUNT_PATH) -> bool:
    """Check whether the given path is a FUSE mount."""
    try:
        # os.path.ismount works for typical mounts
        if os.path.ismount(path):
            return True
        # Fallback: attempt to stat the mountpoint and list it
        try:
            os.listdir(path)
            # If the mountpoint contains rclone-specific marker files, assume mounted
            return False  # default fallback - safer to return False
        except OSError:
            # If listing fails due to unmounted FUSE, treat as not mounted
            return False
    except Exception as exc:
        logger.debug("is_mounted check failed: %s", exc)
        return False


def _resolve_rclone_bin() -> str:
    """Resolve the rclone executable, checking standard system paths if needed."""
    found = shutil.which(RCLONE_BIN)
    if found:
        return found
    if RCLONE_BIN == "rclone":
        for candidate in (
            "/usr/bin/rclone",
            "/usr/local/bin/rclone",
            os.path.expanduser("~/.local/bin/rclone"),
            "/snap/bin/rclone",
        ):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return RCLONE_BIN


def _build_rclone_command(
    remote: str = RCLONE_REMOTE,
    mount_path: str = MOUNT_PATH,
    *,
    allow_other: bool = ALLOW_OTHER,
    log_path: str = RCLONE_LOG,
) -> list[str]:
    """Construct the rclone mount command as a list for subprocess."""
    # Allow specifying explicit rclone config file via env var RCLONE_CONFIG_FILE
    rclone_config = os.getenv("RCLONE_CONFIG_FILE", os.path.expanduser("~/.config/rclone/rclone.conf"))

    flags = [
        "--vfs-cache-mode", VFS_CACHE_MODE,
        "--vfs-cache-max-size", VFS_CACHE_MAX_SIZE,
        "--vfs-read-chunk-size", VFS_READ_CHUNK_SIZE,
        "--dir-cache-time", DIR_CACHE_TIME,
        "--poll-interval", POLL_INTERVAL,
        "--log-file", log_path,
        "--log-level", "INFO",
    ]
    if allow_other:
        flags += ["--allow-other"]
    if READ_ONLY:
        flags += ["--read-only"]

    # If a config file exists, pass it explicitly to rclone to avoid relying on default locations
    cmd = [_resolve_rclone_bin()]
    if rclone_config and os.path.exists(rclone_config):
        cmd += ["--config", rclone_config]
    cmd += ["mount", f"{remote}:", mount_path] + flags
    return cmd


def _cleanup_stale_mount(mount_path: str) -> None:
    """Best-effort cleanup if mount_path is left in a broken FUSE state (e.g. ENOTCONN)."""
    try:
        if os.path.exists(mount_path):
            os.listdir(mount_path)
    except OSError:
        for tool in ("fusermount3", "fusermount"):
            try:
                subprocess.run(
                    [tool, "-uz", mount_path],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                continue


def mount_google_drive(timeout: int = 30) -> bool:
    """
    Attempt to mount the configured rclone remote to MOUNT_PATH.

    Returns True if mounted successfully, False otherwise.
    """
    global _LAST_MOUNT_ERROR
    _LAST_MOUNT_ERROR = None
    logger.info("Attempting to mount Google Drive remote '%s' at '%s'", RCLONE_REMOTE, MOUNT_PATH)

    if not is_authenticated():
        _LAST_MOUNT_ERROR = "Google Drive authentication token is missing. Please sign in first."
        logger.error("Mount prevented: Google Drive authentication required (missing token).")
        return False

    # Basic check: ensure token.json contains a refresh_token; rclone needs it for long-lived mounts
    try:
        import json
        if os.path.exists(TOKEN_FILE):
            with open(TOKEN_FILE, "r", encoding="utf-8") as tf:
                token_obj = json.load(tf)
            if token_obj and not token_obj.get("refresh_token"):
                _LAST_MOUNT_ERROR = (
                    "Saved token.json does not contain a refresh_token. "
                    "Click 'Change Account' and complete the Google sign-in flow again."
                )
                logger.error(
                    "Mount prevented: token.json does not contain a refresh_token. "
                    "Re-authenticate via the web flow in the app to obtain a refresh token "
                    "or run `rclone config reconnect %s:` inside the container after initial auth.",
                    RCLONE_REMOTE,
                )
                return False
    except Exception as exc:
        logger.debug("Could not inspect token file for refresh_token: %s", exc)

    # Ensure rclone remote config exists (best-effort)
    ensure_rclone_remote: Optional[Callable[[str], bool]] = None
    try:
        from .rclone_config import ensure_rclone_remote as _ensure_rclone_remote
        ensure_rclone_remote = _ensure_rclone_remote
    except Exception:
        ensure_rclone_remote = None

    if ensure_rclone_remote is not None:
        try:
            ok = ensure_rclone_remote(RCLONE_REMOTE)
            if not ok:
                logger.warning("rclone config not created for remote '%s'. Mount will likely fail.", RCLONE_REMOTE)
        except Exception as exc:
            logger.debug("Error ensuring rclone config: %s", exc)
    else:
        logger.debug('ensure_rclone_remote is not available')

    if is_mounted(MOUNT_PATH):
        logger.info("Mount point already mounted: %s", MOUNT_PATH)
        return True

    _cleanup_stale_mount(MOUNT_PATH)

    # Ensure mount path exists
    try:
        os.makedirs(MOUNT_PATH, exist_ok=True)
    except Exception as exc:
        _LAST_MOUNT_ERROR = f"Failed to create mount directory {MOUNT_PATH}: {exc}"
        logger.error("Failed to create mount path %s: %s", MOUNT_PATH, exc)
        return False

    log_path = _resolve_log_path()
    allow_other_attempts = [True, False] if ALLOW_OTHER else [False]

    for idx, use_allow_other in enumerate(allow_other_attempts):
        cmd = _build_rclone_command(allow_other=use_allow_other, log_path=log_path)
        logger.debug("rclone command: %s", " ".join(shlex.quote(p) for p in cmd))

        try:
            with open(log_path, "a+", encoding="utf-8") as logf:
                proc = subprocess.Popen(cmd, stdout=logf, stderr=logf, start_new_session=True)
            _pid_write(proc.pid)
            logger.info("Started rclone process with pid %s", proc.pid)

            start = time.time()
            exited_early = False
            while time.time() - start < timeout:
                if is_mounted(MOUNT_PATH):
                    logger.info("Mount successful: %s", MOUNT_PATH)
                    return True
                if proc.poll() is not None:
                    exited_early = True
                    break
                time.sleep(0.5)

            if exited_early:
                _pid_clear()
                recent_log = _read_recent_rclone_log(log_path)
                lower_log = recent_log.lower()
                can_retry_without_allow_other = (
                    use_allow_other
                    and idx + 1 < len(allow_other_attempts)
                    and ("allow_other" in lower_log or "fuse.conf" in lower_log)
                )
                if can_retry_without_allow_other:
                    logger.warning("rclone mount failed with --allow-other; retrying without --allow-other")
                    continue
                _LAST_MOUNT_ERROR = recent_log or f"rclone exited with status {proc.returncode}"
                logger.error("rclone exited early (code=%s): %s", proc.returncode, _LAST_MOUNT_ERROR)
                return False

            recent_log = _read_recent_rclone_log(log_path)
            _LAST_MOUNT_ERROR = recent_log or f"Mount did not appear within {timeout}s (see {log_path})"
            logger.warning("Mount did not appear within timeout (%ds). Check %s for logs.", timeout, log_path)
            return False

        except FileNotFoundError:
            _LAST_MOUNT_ERROR = (
                f"rclone binary '{RCLONE_BIN}' not found in PATH. "
                "Rebuild the Docker image (`docker compose up -d --build`) or install rclone on the host."
            )
            logger.error("rclone binary not found. Make sure rclone is installed and available in PATH.")
            return False
        except Exception as exc:
            _LAST_MOUNT_ERROR = str(exc)
            logger.exception("Failed to start rclone mount: %s", exc)
            return False

    return False


def unmount_google_drive(force: bool = False) -> bool:
    """
    Unmount the configured mount path and stop the rclone process if running.

    Returns True if unmount succeeded or was not mounted.
    """
    logger.info("Attempting to unmount Google Drive at %s", MOUNT_PATH)
    pid = _pid_read()

    # Try fusermount/umount first
    try:
        if is_mounted(MOUNT_PATH):
            # prefer fusermount -u
            try:
                subprocess.run(["fusermount", "-u", MOUNT_PATH], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                # Fallback to umount
                try:
                    subprocess.run(["umount", MOUNT_PATH], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception as e:
                    logger.debug("Unmount commands failed: %s", e)
                    if not force:
                        return False
        else:
            logger.info("Mount path not mounted: %s", MOUNT_PATH)
    except Exception as exc:
        logger.debug("Error during unmount attempt: %s", exc)

    # If we have a recorded pid, try to terminate it
    if pid:
        try:
            logger.debug("Killing rclone process pid %s", pid)
            os.kill(pid, signal.SIGTERM)
            # Give process time to exit
            time.sleep(1)
            try:
                os.kill(pid, 0)
                # still exists
                logger.debug("Process still alive after SIGTERM, sending SIGKILL")
                os.kill(pid, signal.SIGKILL)
            except OSError:
                # process gone
                pass
        except Exception as exc:
            logger.debug("Failed to kill rclone process %s: %s", pid, exc)

    _pid_clear()
    logger.info("Unmount sequence completed for %s", MOUNT_PATH)
    return True


def get_mount_status() -> Dict[str, object]:
    """Return a small status dictionary about mount."""
    status = {
        "mount_path": MOUNT_PATH,
        "remote": RCLONE_REMOTE,
        "mounted": is_mounted(MOUNT_PATH),
        "pid": _pid_read(),
        "auth_present": is_authenticated(),
        "log_file": RCLONE_LOG,
    }
    return status
