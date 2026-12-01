#!/usr/bin/env python3
"""
RoadShield — auto_upload.py
===========================
Background queue that uploads every not-yet-uploaded recording to the
dashboard on its own — no "Start Sync" from the dashboard needed — while
keeping the uplink free for live viewing:

  * Order: all "sub" (low-res, dir ends in "_sub") recordings first, then
    "main"; within each tier newest → oldest by the date/time in the
    recording's path (camX/YYYY-MM-DD/HH-MM-SS.mp4). The queue is rebuilt
    after every file, so a freshly finished sub recording jumps ahead of
    older main ones.
  * File names/paths are uploaded unchanged (same relative_path as the
    manual sync), so the server-side layout stays date-based. Content is
    remuxed to a regular MP4 first (lossless, see mp4_remux.py).
  * Live streaming has priority: while anyone watches a live stream the
    upload keeps going but is paced by bandwidth.Governor to whatever the
    link has left (it backs off as soon as the uplink queue grows). Without
    a governor (old behaviour) it pauses while anyone watches.
  * Steps aside completely while a manual dashboard sync is running.
  * The recording currently being written is skipped until it is finished.
  * Local files are NOT deleted — recording-cleanup.py still handles disk
    space. Uploaded files are remembered in ~/.roadshield/uploaded_recordings.json
    (and double-checked against the server's verify endpoint), so nothing
    is uploaded twice, even across restarts.

Extra pause conditions (e.g. "stop uploading once GPS says we've arrived at
the site") plug in via AutoUploader.add_block_check(fn): fn() returns a
reason string to pause, or None to allow uploading.
"""

import hashlib
import json
import os
import threading
import time
from datetime import datetime

import requests

from mp4_remux import cleanup_stale_temp_files, remux_for_upload

CHUNK_SIZE = 10 * 1024 * 1024      # must match the manual sync's chunking
MEDIAMTX_API = "http://127.0.0.1:9997"
CHECK_INTERVAL = 2                 # seconds between live-viewer checks while blocked
RESUME_GRACE = 15                  # seconds with no viewers before uploading again
IDLE_RESCAN = 60                   # seconds between scans when nothing is pending
FILE_SETTLE_SECONDS = 120          # unmodified this long → recording is finished
RETRY_AFTER_FAILURE = 600          # seconds before retrying a file that failed
NETWORK_BACKOFF = 60               # pause after a failure before trying the next file
STATE_FILE = os.path.expanduser("~/.roadshield/uploaded_recordings.json")
# Recordings of the TandemVu zoom lens at full resolution (channel 101 of a
# camera that also has a fixed lens on 201) are kept on the car, not uploaded
# (user decision 2026-12-01: they were the bulk of the LTE/QNAP traffic).
# Its _sub stream is still uploaded. Turn back on with
# {"upload_zoom_main": true} in ~/.roadshield/collector.json.
SETTINGS_FILE = os.path.expanduser("~/.roadshield/collector.json")
MEDIAMTX_YML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mediamtx.yml")


def zoom_main_dirs():
    """Recording folders (= MediaMTX path names) that hold the zoom lens at
    full resolution: source .../Channels/101 on an IP that also serves 201."""
    try:
        with open(SETTINGS_FILE) as f:
            if json.load(f).get("upload_zoom_main"):
                return set()
    except Exception:
        pass
    paths, by_ip = {}, {}
    name = None
    try:
        for line in open(MEDIAMTX_YML):
            if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
                name = line.strip()[:-1]
            elif name and "source:" in line and "/Channels/" in line:
                src = line.split("source:", 1)[1].strip()
                ip = src.split("@")[-1].split("/")[0].split(":")[0]
                ch = src.rsplit("/Channels/", 1)[1].strip().strip("'\"")
                paths[name] = (ip, ch)
                by_ip.setdefault(ip, set()).add(ch)
    except Exception:
        return set()
    return {n for n, (ip, ch) in paths.items() if ch == "101" and "201" in by_ip.get(ip, set())}
# The file being uploaded when the car last switched off — resumed first.
IN_PROGRESS_FILE = os.path.expanduser("~/.roadshield/upload_in_progress.json")

# MediaMTX reader types that mean a person is watching. rtspSession is only
# counted when it comes from outside this device — local consumers (AI
# detection, transcoder) read RTSP over loopback and aren't viewers.
VIEWER_READER_TYPES = {"hlsMuxer", "webRTCSession"}
REMOTE_CHECK_READER_TYPES = {"rtspSession": "rtspsessions", "rtspsSession": "rtspssessions"}


class _Abort(Exception):
    """Current file must be dropped (manual sync took over) — retried later from scratch."""


class AutoUploader(threading.Thread):
    def __init__(self, recordings_dir, laravel_url, token, server_id, log,
                 is_manual_sync_running=lambda: False, governor=None):
        super().__init__(daemon=True, name="auto-upload")
        self.recordings_dir = recordings_dir
        base = laravel_url.rstrip("/") + "/api/surveillance/recordings"
        self.chunk_url = base + "/upload-chunk"
        self.verify_url = base + "/verify"
        self.status_url = base + "/upload-status"
        self.partials_url = base + "/upload-partials"
        self._partials_cache = (0.0, {})
        self.token = token
        self.server_id = server_id
        self.log = log
        self.is_manual_sync_running = is_manual_sync_running
        self.governor = governor
        # With a governor, live viewers only slow the upload down (stream first,
        # upload gets the rest); without one, they pause it.
        self._block_checks = [self._manual_sync_check] + ([] if governor else [self._live_viewer_check])
        self._uploaded = self._load_state()
        self._failed_until = {}  # rel_path -> retry-after timestamp
        self._last_block_reason = None
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {token}"

    # ── Pause conditions ───────────────────────────────────────────────────
    def add_block_check(self, fn):
        """fn() -> reason string to pause uploading, or None. E.g. GPS geofence."""
        self._block_checks.append(fn)

    def _manual_sync_check(self):
        return "manual sync running" if self.is_manual_sync_running() else None

    def _live_viewer_check(self):
        try:
            paths = requests.get(f"{MEDIAMTX_API}/v3/paths/list", timeout=2).json().get("items", [])
        except Exception:
            return None  # MediaMTX down → nobody can be watching live
        watching = []
        for p in paths:
            for reader in p.get("readers", []):
                rtype = reader.get("type")
                if rtype in VIEWER_READER_TYPES or (
                        rtype in REMOTE_CHECK_READER_TYPES and self._is_remote(rtype, reader.get("id"))):
                    watching.append(f"{p.get('name')}({rtype})")
        return f"live viewers: {', '.join(watching)}" if watching else None

    def _is_remote(self, rtype, session_id):
        try:
            s = requests.get(f"{MEDIAMTX_API}/v3/{REMOTE_CHECK_READER_TYPES[rtype]}/get/{session_id}",
                             timeout=2).json()
            host = s.get("remoteAddr", "").rsplit(":", 1)[0].strip("[]")
            return not (host.startswith("127.") or host == "::1")
        except Exception:
            return True  # can't tell → assume a real viewer, protect the live stream

    def _block_reason(self):
        for check in self._block_checks:
            try:
                reason = check()
            except Exception as e:
                reason = None
                self.log.warning(f"[auto-upload] block check {check} failed: {e}")
            if reason:
                return reason
        return None

    def _wait_until_clear(self, abort_on_manual=False):
        """Block while any pause condition holds; then require RESUME_GRACE
        seconds of continuous all-clear. With abort_on_manual (mid-file),
        raises _Abort if a manual sync took over — its upload must not
        interleave with ours."""
        clear_since = None
        while True:
            reason = self._block_reason()
            if reason:
                clear_since = None
                if reason != self._last_block_reason:
                    self.log.info(f"[auto-upload] paused — {reason}")
                    self._last_block_reason = reason
                if abort_on_manual and reason == "manual sync running":
                    raise _Abort(reason)
            else:
                if self._last_block_reason is None:
                    return
                clear_since = clear_since or time.time()
                if time.time() - clear_since >= RESUME_GRACE:
                    self.log.info("[auto-upload] resumed — no live viewers")
                    self._last_block_reason = None
                    return
            time.sleep(CHECK_INTERVAL)

    # ── Queue ──────────────────────────────────────────────────────────────
    def _load_state(self):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_state(self):
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._uploaded, f)
        os.replace(tmp, STATE_FILE)

    @staticmethod
    def _recorded_at(rel_path, path):
        parts = rel_path.split("/")
        try:
            return datetime.strptime(f"{parts[-2]} {os.path.splitext(parts[-1])[0][:8]}",
                                     "%Y-%m-%d %H-%M-%S").timestamp()
        except (ValueError, IndexError):
            return os.path.getmtime(path)

    def _pending(self):
        now = time.time()
        pending, existing = [], set()
        skip = zoom_main_dirs()
        if skip != getattr(self, "_skip_logged", None):
            self._skip_logged = skip
            if skip:
                self.log.info(f"[auto-upload] zoom lens full-resolution recordings stay on the car, not uploaded: "
                              f"{', '.join(sorted(skip))} (upload_zoom_main=false)")
        for root, _dirs, files in os.walk(self.recordings_dir):
            for name in files:
                if not name.endswith(".mp4") or ".sync1080p." in name:
                    continue
                path = os.path.join(root, name)
                rel = os.path.relpath(path, self.recordings_dir).replace(os.sep, "/")
                existing.add(rel)
                if rel.split("/")[0] in skip:
                    continue
                try:
                    st = os.stat(path)
                except FileNotFoundError:
                    continue
                if (st.st_size == 0 or now - st.st_mtime < FILE_SETTLE_SECONDS
                        or self._uploaded.get(rel) == st.st_size
                        or self._failed_until.get(rel, 0) > now):
                    continue
                tier = 0 if rel.split("/")[0].endswith("_sub") else 1
                pending.append((tier, -self._recorded_at(rel, path), path, rel, st.st_size))
        # Forget files recording-cleanup.py has deleted.
        stale = [k for k in self._uploaded if k not in existing]
        if stale:
            for k in stale:
                del self._uploaded[k]
            self._save_state()
        # Finish the file an earlier run was in the middle of before anything
        # newer, or its chunks wait on the server for days.
        # Highest priority: the file this run was in the middle of, then every
        # other file the server already holds chunks of (most complete first),
        # so started uploads are finished instead of piling up on the server.
        current = self._in_progress()
        partials = self._server_partials()
        out = []
        for p in pending:
            if p[3] == current:
                p = (-1e9,) + p[1:]
            else:
                part = partials.get(hashlib.md5(p[3].encode()).hexdigest())
                if part:
                    done = part.get("received", 0) / max(1, part.get("total") or 1)
                    p = (-1 - done,) + p[1:]
            out.append(p)
        out.sort()
        n_part = sum(1 for p in out if p[0] < 0)
        if n_part and n_part != getattr(self, "_partials_logged", None):
            self.log.info(f"[auto-upload] finishing {n_part} partly uploaded file(s) first")
        self._partials_logged = n_part
        return out

    def _server_partials(self):
        """{md5(rel): {received, total, idle_h}} of files the server holds chunks of
        for this car (refreshed every 5 min; {} if the server predates it)."""
        ts, data = self._partials_cache
        if time.time() - ts < 300:
            return data
        try:
            r = self._session.post(self.partials_url, timeout=30, json={"jetson_name": self.server_id},
                                   headers={"Accept": "application/json"})
            data = r.json().get("partials") or {} if r.status_code == 200 else {}
        except Exception:
            data = {}
        self._partials_cache = (time.time(), data)
        return data

    @staticmethod
    def _in_progress():
        try:
            with open(IN_PROGRESS_FILE) as f:
                return json.load(f).get("rel")
        except Exception:
            return None

    @staticmethod
    def _set_in_progress(rel):
        try:
            if rel is None:
                os.remove(IN_PROGRESS_FILE)
                return
            os.makedirs(os.path.dirname(IN_PROGRESS_FILE), exist_ok=True)
            tmp = IN_PROGRESS_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"rel": rel, "since": time.time()}, f)
            os.replace(tmp, IN_PROGRESS_FILE)
        except OSError:
            pass

    # ── Upload ─────────────────────────────────────────────────────────────
    def _verify(self, rel, size):
        """Returns (verified, server_size)."""
        r = self._session.post(self.verify_url, timeout=30, json={
            "jetson_name": self.server_id, "relative_path": rel, "expected_size": size})
        r.raise_for_status()
        data = r.json()
        return data.get("verified") is True, data.get("server_size")

    def _upload(self, path, rel, _local_size):
        # Upload a regular-MP4 copy (index at front, hvc1) — see mp4_remux.py.
        upload_path, is_temp = remux_for_upload(path, self.log)
        try:
            return self._upload_file(upload_path, rel, os.path.getsize(upload_path))
        finally:
            if is_temp:
                try:
                    os.remove(upload_path)
                except OSError:
                    pass

    @staticmethod
    def _file_sha256(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return h.hexdigest()

    def _server_chunks(self, rel, total_chunks, file_sha, size):
        """{index: sha256} of the chunks the server already holds for this
        exact file version; {} if none or the server predates upload-status."""
        try:
            r = self._session.post(self.status_url, timeout=60, json={
                "jetson_name": self.server_id, "relative_path": rel, "total_chunks": total_chunks,
                "file_sha256": file_sha, "file_size": size})
            if r.status_code == 200:
                return {int(k): v for k, v in (r.json().get("received") or {}).items()}
        except Exception as e:
            self.log.warning(f"[auto-upload] upload-status failed for {rel}: {e} — sending every chunk")
        return {}

    def _upload_file(self, path, rel, size):
        verified, server_size = self._verify(rel, size)
        if verified:
            return "already on server"
        # A different-size copy on the server (e.g. an interrupted earlier
        # upload) must be overwritten, or chunk 0 just reports "skipped".
        overwrite = "1" if server_size is not None else "0"
        total_chunks = max(1, (size + CHUNK_SIZE - 1) // CHUNK_SIZE)
        file_sha = self._file_sha256(path)
        # Resume: chunks the server already holds (same bytes) are not sent again.
        have = self._server_chunks(rel, total_chunks, file_sha, size)
        if have:
            self.log.info(f"[auto-upload] {rel}: resuming — {len(have)}/{total_chunks} chunks already on server")
        self._set_in_progress(rel)
        sent_bytes, sent_any = 0, False
        t0 = time.time()
        with open(path, "rb") as f:
            for idx in range(total_chunks):
                data = f.read(CHUNK_SIZE)
                chunk_sha = hashlib.sha256(data).hexdigest()
                # The last chunk is always sent when nothing else was: it is
                # what triggers the merge on the server.
                if have.get(idx) == chunk_sha and (sent_any or idx < total_chunks - 1):
                    continue
                self._wait_until_clear(abort_on_manual=True)  # pause here while someone watches live
                for attempt in range(3):
                    try:
                        fields = {
                            "jetson_name": self.server_id, "relative_path": rel,
                            "chunk_index": str(idx), "total_chunks": str(total_chunks),
                            "overwrite": overwrite, "chunk_sha256": chunk_sha,
                            "file_sha256": file_sha, "file_size": str(size)}
                        if self.governor:  # paced: the live stream keeps its bandwidth
                            body, headers = self.governor.multipart(
                                fields, "file", f"chunk_{idx}", data, "application/octet-stream", kind="video")
                            r = self._session.post(self.chunk_url, timeout=120, data=body, headers=headers)
                        else:
                            r = self._session.post(self.chunk_url, timeout=120, files={
                                "file": (f"chunk_{idx}", data, "application/octet-stream")}, data=fields)
                        body = r.json() if r.status_code in (200, 409, 422) else {}
                        if body.get("success"):
                            break
                        err = body.get("error") or f"HTTP {r.status_code}: {r.text[:200]}"
                        if r.status_code == 409:  # merged file didn't match: server dropped it, start over
                            raise RuntimeError(err)
                    except RuntimeError:
                        raise
                    except Exception as e:
                        err = str(e)
                    time.sleep(2)
                else:
                    raise RuntimeError(f"chunk {idx}/{total_chunks} failed: {err}")
                sent_any = True
                sent_bytes += len(data)
                if idx == 0 and body.get("status") == "skipped":
                    break
        if not self._verify(rel, size)[0]:
            raise RuntimeError("server verification failed after upload (missing or size mismatch)")
        self._set_in_progress(None)
        mbps = sent_bytes * 8 / 1e6 / max(time.time() - t0, 0.001)
        saved = f", {(size - sent_bytes) / 1e6:.1f}MB already there" if sent_bytes < size else ""
        return f"uploaded {size / 1e6:.1f}MB (sent {sent_bytes / 1e6:.1f}MB at {mbps:.1f}Mbps{saved})"

    def run(self):
        cleanup_stale_temp_files()
        self.log.info(f"[auto-upload] started — {len(self._uploaded)} files already uploaded")
        while True:
            try:
                self._wait_until_clear()
                pending = self._pending()
                if not pending:
                    time.sleep(IDLE_RESCAN)
                    continue
                _tier, _ts, path, rel, size = pending[0]
                self.log.info(f"[auto-upload] {rel} ({size / 1e6:.1f}MB) — {len(pending)} in queue")
                try:
                    result = self._upload(path, rel, size)
                except _Abort:
                    continue  # manual sync took over; _wait_until_clear() blocks until it ends
                except FileNotFoundError:
                    continue  # deleted by recording-cleanup.py meanwhile
                except Exception as e:
                    self.log.warning(f"[auto-upload] {rel} failed: {e} — retrying in {RETRY_AFTER_FAILURE}s")
                    self._failed_until[rel] = time.time() + RETRY_AFTER_FAILURE
                    time.sleep(NETWORK_BACKOFF)
                    continue
                self._uploaded[rel] = size
                self._failed_until.pop(rel, None)
                self._save_state()
                self.log.info(f"[auto-upload] {rel}: {result}")
            except Exception as e:  # never let the thread die
                self.log.error(f"[auto-upload] unexpected error: {e}")
                time.sleep(NETWORK_BACKOFF)
