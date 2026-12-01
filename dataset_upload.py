#!/usr/bin/env python3
"""
RoadShield — dataset_upload.py
==============================
Uploads the training images that data_collector.py stores locally
(dataset/<device>/<cam_ip>/{fixed,ptz}/<date>/*.jpg + index.jsonl) to the
dashboard, in parallel with — and independent of — the recordings upload
(auto_upload.py). The QNAP agent then pulls them like any recording and the
server deletes its copy, so on the QNAP they land in:

    /share/Recordings/AI-Dataset/<date>/<vehicle>/
        <vehicle>_<car>_cam<octet>-<fixed|zoom>_<YYYYMMDD-HHMMSS-mmm>[_p.._t.._z..].jpg

(the server prefixes the vehicle number, which the car doesn't know).

Every image also carries its metadata inside the file:
  * EXIF: DateTimeOriginal (+ milliseconds, + UTC offset), ImageDescription
    "<car> <camera ip> <lens> <time>", Software "RoadShield" — shown by any
    photo viewer / QNAP QuMagie.
  * JPEG comment (COM): the full index.jsonl record as JSON (device, car,
    camera ip, lens, time, PTZ position/zoom, vanishing point, cone boxes…).

Progress is a byte offset per index.jsonl in
~/.roadshield/dataset_uploaded.json, so nothing is sent twice across
restarts; the newest day goes first. Live streaming has priority: while
anyone watches, uploads are paced by bandwidth.Governor to the bandwidth
the stream leaves free (shared with the recordings upload). Local images are not deleted.
Turn off per car with {"dataset_upload": false} in ~/.roadshield/collector.json.
"""

import datetime as dt
import glob
import hashlib
import json
import os
import getpass
import struct
import threading
import time

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATASET_DIR = os.path.join(SCRIPT_DIR, "dataset")
STATE_FILE = os.path.expanduser("~/.roadshield/dataset_uploaded.json")
SETTINGS_JSON = os.path.expanduser("~/.roadshield/collector.json")
REMOTE_DIR = "AI-Dataset"           # must match RecordingUploadController::DATASET_DIR
IDLE_RESCAN = 60                    # s between scans when everything is uploaded
NETWORK_BACKOFF = 60                # s after a failed upload
DISK_FULL_BACKOFF = 600             # s after the server says its disk is low (507)
SAVE_EVERY = 20                     # images between state saves
LENS_NAME = {"fixed": "fixed", "ptz": "zoom"}


# ── metadata inside the JPEG ───────────────────────────────────────────────
def _ifd(entries, offset, next_ifd=0):
    """Little-endian TIFF IFD. entries: [(tag, type, count, bytes)], sorted.
    Returns (ifd_bytes, data_bytes) with data placed right after the IFD."""
    n = len(entries)
    data_off = offset + 2 + n * 12 + 4
    ifd, data = struct.pack("<H", n), b""
    for tag, typ, count, val in entries:
        if len(val) <= 4:
            ifd += struct.pack("<HHI", tag, typ, count) + val.ljust(4, b"\0")
        else:
            ifd += struct.pack("<HHII", tag, typ, count, data_off + len(data))
            data += val + (b"\0" if len(val) % 2 else b"")
    return ifd + struct.pack("<I", next_ifd), data


def _exif(taken: dt.datetime, description: str) -> bytes:
    def asc(s):
        b = s.encode("ascii", "replace") + b"\0"
        return (2, len(b), b)
    stamp = taken.strftime("%Y:%m:%d %H:%M:%S")
    offset = taken.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}" if offset else ""
    ifd0 = [(0x010E, *asc(description)), (0x0131, *asc("RoadShield data_collector")),
            (0x0132, *asc(stamp)), (0x8769, 4, 1, b"")]  # Exif IFD pointer, filled below
    exif = [(0x9003, *asc(stamp)), (0x9291, *asc(f"{taken.microsecond // 1000:03d}"))]
    if offset:
        exif.append((0x9011, *asc(offset)))
    exif.sort()
    # Size IFD0 first (pointer value doesn't change its size), then place Exif IFD after it.
    probe, probe_data = _ifd([e if e[0] != 0x8769 else (0x8769, 4, 1, b"\0" * 4) for e in ifd0], 8)
    exif_off = 8 + len(probe) + len(probe_data)
    ifd0 = [e if e[0] != 0x8769 else (0x8769, 4, 1, struct.pack("<I", exif_off)) for e in ifd0]
    a, a_data = _ifd(ifd0, 8)
    b, b_data = _ifd(exif, exif_off)
    tiff = b"II*\0" + struct.pack("<I", 8) + a + a_data + b + b_data
    payload = b"Exif\0\0" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def tag_jpeg(jpeg: bytes, taken: dt.datetime, description: str, comment: dict) -> bytes:
    """Insert EXIF (unless the camera already wrote one) and a JSON comment
    right after the JPEG's SOI/APP0 header. Pixels are untouched."""
    if jpeg[:2] != b"\xff\xd8":
        return jpeg
    pos = 2
    if jpeg[2:4] == b"\xff\xe0":  # keep JFIF APP0 first, as the standard wants
        pos = 4 + struct.unpack(">H", jpeg[4:6])[0]
    has_exif = b"Exif\0\0" in jpeg[:min(len(jpeg), 4096)]
    com = json.dumps(comment, separators=(",", ":"), ensure_ascii=True).encode()[:65000]
    extra = (b"" if has_exif else _exif(taken, description)) + b"\xff\xfe" + struct.pack(">H", len(com) + 2) + com
    return jpeg[:pos] + extra + jpeg[pos:]


# ── uploader ───────────────────────────────────────────────────────────────
class DatasetUploader(threading.Thread):
    def __init__(self, laravel_url, token, server_id, log, block_checks=(), governor=None):
        super().__init__(daemon=True, name="dataset-upload")
        self.url = laravel_url.rstrip("/") + "/api/surveillance/recordings/upload"
        self.server_id = server_id
        self.log = log
        self.block_checks = list(block_checks)
        self.governor = governor
        self.car = getpass.getuser()  # q8bN — every car has the same hostname (radxa-dragon-q8b)
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"
        self.state = self._load_state()
        self._paused = None

    def _load_state(self):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_state(self):
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE + ".tmp", "w") as f:
            json.dump(self.state, f)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)

    @staticmethod
    def _enabled():
        try:
            with open(SETTINGS_JSON) as f:
                return json.load(f).get("dataset_upload", True) is not False
        except Exception:
            return True

    def _blocked(self):
        for check in self.block_checks:
            try:
                reason = check()
            except Exception:
                reason = None
            if reason:
                return reason
        return None

    def _wait_clear(self):
        while True:
            reason = self._blocked() or (None if self._enabled() else "disabled in collector.json")
            if not reason:
                if self._paused:
                    self.log.info("[dataset-upload] resumed")
                    self._paused = None
                return
            if reason != self._paused:
                self.log.info(f"[dataset-upload] paused — {reason}")
                self._paused = reason
            time.sleep(5)

    def _indexes(self):
        """index.jsonl files, newest day first."""
        files = glob.glob(os.path.join(DATASET_DIR, "*", "*", "*", "*", "index.jsonl"))
        return sorted(files, key=lambda p: (os.path.basename(os.path.dirname(p)), p), reverse=True)

    def _remote_name(self, rec, fname):
        taken = dt.datetime.fromisoformat(rec["time"])
        if taken.tzinfo is None:
            taken = taken.astimezone()  # car clock is local (UAE) time
        octet = str(rec.get("camera_ip", "0")).split(".")[-1]
        lens = LENS_NAME.get(rec.get("lens"), rec.get("lens", "x"))
        extra = os.path.splitext(fname)[0][10:]  # "HHMMSS_mmm" + "_p.._t.._z.." for zoom shots
        name = f"{self.car}_cam{octet}-{lens}_{taken.strftime('%Y%m%d-%H%M%S')}-{taken.microsecond // 1000:03d}{extra}.jpg"
        name = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)
        return taken, lens, name

    def _upload_one(self, folder, rec):
        fname = rec.get("file")
        path = os.path.join(folder, fname or "")
        if not fname or not os.path.isfile(path):
            return "missing"
        taken, lens, name = self._remote_name(rec, fname)
        with open(path, "rb") as f:
            jpeg = f.read()
        meta = dict(rec, car=self.car, lens_name=lens, time=taken.isoformat(timespec="milliseconds"))
        desc = f"{self.car} camera {rec.get('camera_ip')} {lens} lens {taken.isoformat(timespec='seconds')}"
        body = tag_jpeg(jpeg, taken, desc, meta)
        fields = {"jetson_name": self.server_id,
                  "relative_path": f"{REMOTE_DIR}/{taken.strftime('%Y-%m-%d')}/{name}",
                  "file_sha256": hashlib.sha256(body).hexdigest()}
        if self.governor:  # paced while someone watches live
            payload, headers = self.governor.multipart(fields, "file", name, body, "image/jpeg", kind="images")
            r = self.session.post(self.url, timeout=60, data=payload, headers=headers)
        else:
            r = self.session.post(self.url, timeout=60, files={"file": (name, body, "image/jpeg")}, data=fields)
        if r.status_code == 507:
            return "disk"
        js = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code == 200 and js.get("success"):
            return js.get("status", "uploaded")
        raise RuntimeError(js.get("error") or f"HTTP {r.status_code}: {r.text[:200]}")

    def _process(self, index_path):
        """Upload everything after the saved offset. Returns images sent."""
        key = os.path.relpath(index_path, DATASET_DIR)
        offset = self.state.get(key, 0)
        size = os.path.getsize(index_path)
        if size <= offset:
            return 0
        with open(index_path, "rb") as f:
            f.seek(offset)
            chunk = f.read(size - offset)
        end = chunk.rfind(b"\n")
        if end < 0:
            return 0  # only a half-written line so far
        folder = os.path.dirname(index_path)
        sent, pos = 0, 0
        for raw in chunk[:end + 1].split(b"\n")[:-1]:
            line_end = pos + len(raw) + 1
            line = raw.replace(b"\0", b"").strip()  # power loss can leave NUL blocks
            if line:
                try:
                    rec = json.loads(line)
                except ValueError:
                    rec = None
                if rec:
                    self._wait_clear()
                    status = self._upload_one(folder, rec)
                    if status == "disk":
                        self.log.warning("[dataset-upload] server disk low — waiting")
                        self.state[key] = offset + pos
                        self._save_state()
                        time.sleep(DISK_FULL_BACKOFF)
                        return sent
                    if status != "missing":
                        sent += 1
            pos = line_end
            self.state[key] = offset + pos
            if sent and sent % SAVE_EVERY == 0:
                self._save_state()
        self._save_state()
        return sent

    def run(self):
        time.sleep(30)  # let the stream/websocket come up first
        self.log.info(f"[dataset-upload] started — {len(self.state)} index files tracked, to {REMOTE_DIR}/")
        while True:
            try:
                total = 0
                for idx in self._indexes():
                    n = self._process(idx)
                    if n:
                        total += n
                        self.log.info(f"[dataset-upload] {os.path.relpath(idx, DATASET_DIR)}: {n} images uploaded")
                if not total:
                    time.sleep(IDLE_RESCAN)
            except Exception as e:  # network down, server error … retry later, never die
                self._save_state()
                self.log.warning(f"[dataset-upload] {e} — retrying in {NETWORK_BACKOFF}s")
                time.sleep(NETWORK_BACKOFF)
