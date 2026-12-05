#!/usr/bin/env python3
"""
RoadShield — recording-cleanup.py
===================================
Keeps the disk from filling: when the filesystem holding recordings/ is
more than DISK_MAX_PCT % used, the oldest recording files (all streams
together) are deleted until it is back at DISK_TARGET_PCT %. Recordings
are otherwise kept as long as there is room — MediaMTX's own age-based
deletion is turned off (recordDeleteAfter: 0s, sync_camera_config.py).
The file auto_upload.py is in the middle of uploading is never deleted.

Runs as a background daemon alongside MediaMTX and camera-control.py.

Usage:
  python3 recording-cleanup.py
"""

import json
import os
import time
import logging
import signal
import sys

# ─── Configuration ──────────────────────────────────────────────────────────
RECORDINGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")
CHECK_INTERVAL = 60    # Seconds between size checks

# Disk-use thresholds (percent of the filesystem, like `df`).
DISK_MAX_PCT = 90      # start deleting above this
DISK_TARGET_PCT = 88   # ...down to this

IN_PROGRESS_FILE = os.path.expanduser("~/.roadshield/upload_in_progress.json")


# ─── Logging ────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [rec-cleanup] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ─── Graceful shutdown ──────────────────────────────────────────────────────
_shutdown = False

def signal_handler(sig, frame):
    global _shutdown
    log.info("Shutdown signal received.")
    _shutdown = True

signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def bytes_to_gb(b: int) -> float:
    """Convert bytes to gigabytes."""
    return b / (1024 ** 3)


def gb_to_bytes(gb: float) -> int:
    """Convert gigabytes to bytes."""
    return int(gb * (1024 ** 3))


def get_all_recording_files(path: str) -> list:
    """
    Get all recording files sorted by modification time (oldest first).
    Returns list of (filepath, size_bytes, mtime) tuples.
    """
    files = []
    try:
        for entry in os.scandir(path):
            if not entry.is_dir():
                continue
            for dirpath, _dirnames, filenames in os.walk(entry.path):
                for f in filenames:
                    fp = os.path.join(dirpath, f)
                    try:
                        stat = os.stat(fp)
                        files.append((fp, stat.st_size, stat.st_mtime))
                    except OSError:
                        pass
    except OSError:
        pass

    # Sort by modification time — oldest first
    files.sort(key=lambda x: x[2])
    return files


def disk_usage(path: str):
    """(used_bytes, total_bytes) of the filesystem holding `path`, as df counts it."""
    st = os.statvfs(path)
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    return used, used + avail


def _uploading_now():
    """Absolute path of the file auto_upload.py is uploading, or None."""
    try:
        with open(IN_PROGRESS_FILE) as f:
            rel = json.load(f).get("rel")
        return os.path.join(RECORDINGS_DIR, rel) if rel else None
    except Exception:
        return None


def cleanup_recordings():
    """Delete the oldest recordings while the disk is above DISK_MAX_PCT %."""
    if not os.path.isdir(RECORDINGS_DIR):
        return
    used, total = disk_usage(RECORDINGS_DIR)
    if total <= 0 or used * 100 <= DISK_MAX_PCT * total:
        log.debug(f"Disk {used * 100 / max(total, 1):.1f}% used — within limit ({DISK_MAX_PCT}%)")
        return

    target = total * DISK_TARGET_PCT // 100
    log.warning(
        f"Disk {used * 100 / total:.1f}% used (> {DISK_MAX_PCT}%). "
        f"Deleting oldest recordings down to {DISK_TARGET_PCT}%..."
    )
    keep = _uploading_now()
    deleted_count = 0
    deleted_bytes = 0
    for filepath, file_size, _mtime in get_all_recording_files(RECORDINGS_DIR):
        if used <= target:
            break
        if filepath == keep:
            continue
        try:
            os.remove(filepath)
            used -= file_size
            deleted_count += 1
            deleted_bytes += file_size
            log.info(f"Deleted: {filepath} ({bytes_to_gb(file_size):.3f} GB)")
        except OSError as e:
            log.error(f"Failed to delete {filepath}: {e}")

    _remove_empty_dirs(RECORDINGS_DIR)
    used, total = disk_usage(RECORDINGS_DIR)
    log.info(
        f"Cleanup complete: deleted {deleted_count} files "
        f"({bytes_to_gb(deleted_bytes):.2f} GB freed). Disk now {used * 100 / total:.1f}% used"
    )


def _remove_empty_dirs(path: str):
    """Remove empty subdirectories (but not the root recordings dir)."""
    try:
        for dirpath, dirnames, filenames in os.walk(path, topdown=False):
            if dirpath == path:
                continue
            if not os.listdir(dirpath):
                try:
                    os.rmdir(dirpath)
                    log.debug(f"Removed empty directory: {dirpath}")
                except OSError:
                    pass
    except OSError:
        pass


def main():
    log.info("=" * 60)
    log.info("RoadShield Recording Cleanup Service")
    log.info(f"  Recordings : {RECORDINGS_DIR}")
    log.info(f"  Disk limit : delete oldest above {DISK_MAX_PCT}% used, down to {DISK_TARGET_PCT}%")
    log.info(f"  Check every: {CHECK_INTERVAL}s")
    log.info("=" * 60)

    # Ensure recordings directory exists
    os.makedirs(RECORDINGS_DIR, exist_ok=True)

    while not _shutdown:
        try:
            cleanup_recordings()
        except Exception as e:
            log.error(f"Unexpected error during cleanup: {e}")

        # Sleep in small intervals to allow graceful shutdown
        for _ in range(CHECK_INTERVAL):
            if _shutdown:
                break
            time.sleep(1)

    log.info("Recording cleanup service stopped.")


if __name__ == "__main__":
    main()
