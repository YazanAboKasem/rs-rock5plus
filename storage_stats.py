#!/usr/bin/env python3
"""
RoadShield — storage_stats.py
=============================
Read-only snapshot of what this car stores and what it has not uploaded yet,
per camera (device settings → "Storage" button, WS event storage.stats).

    disk:    total / used / free of the recordings disk
    cameras: per camera IP —
        video  (recordings/<path>/…mp4): bytes, files, pending (not uploaded),
               kept (zoom lens full resolution, stays on the car by design)
        images (dataset/<id>/<ip>/{fixed,ptz}/…): count, bytes, pending

"Uploaded" comes from the uploaders' own state files:
  ~/.roadshield/uploaded_recordings.json  (rel path → size uploaded)
  ~/.roadshield/dataset_uploaded.json     (index.jsonl → byte offset sent)

Run by hand:  python3 storage_stats.py
"""

import glob
import json
import os
import shutil
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REC_DIR = os.path.join(SCRIPT_DIR, "recordings")
DATASET_DIR = os.path.join(SCRIPT_DIR, "dataset")
MEDIAMTX_YML = os.path.join(SCRIPT_DIR, "mediamtx.yml")
REC_STATE = os.path.expanduser("~/.roadshield/uploaded_recordings.json")
DS_STATE = os.path.expanduser("~/.roadshield/dataset_uploaded.json")
SETTLE = 120        # s — a file written to more recently is still recording


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def path_sources():
    """MediaMTX path name → (ip, channel) from mediamtx.yml."""
    out, name = {}, None
    try:
        for line in open(MEDIAMTX_YML):
            if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
                name = line.strip()[:-1]
            elif name and "source:" in line and "rtsp" in line:
                src = line.split("source:", 1)[1].strip().strip("'\"")
                ip = src.split("@")[-1].split("/")[0].split(":")[0]
                ch = src.rsplit("/Channels/", 1)[1].strip("'\"") if "/Channels/" in src else ""
                out[name] = (ip, ch)
    except Exception:
        pass
    return out


def _cam(cams, ip):
    return cams.setdefault(ip, {
        "ip": ip, "paths": {},
        "video": {"bytes": 0, "files": 0, "pending_bytes": 0, "pending_files": 0,
                  "kept_bytes": 0, "kept_files": 0, "recording_bytes": 0},
        "images": {"count": 0, "bytes": 0, "pending_count": 0, "pending_bytes": 0,
                   "fixed": 0, "zoom": 0},
    })


def collect():
    t0 = time.time()
    try:
        from auto_upload import zoom_main_dirs
        keep = zoom_main_dirs()
    except Exception:
        keep = set()
    sources = path_sources()
    uploaded = _load(REC_STATE)
    cams = {}
    now = time.time()

    # ── video recordings ──
    oldest = newest = None
    if os.path.isdir(REC_DIR):
        for path_name in sorted(os.listdir(REC_DIR)):
            pdir = os.path.join(REC_DIR, path_name)
            if not os.path.isdir(pdir):
                continue
            ip, ch = sources.get(path_name, ("?", ""))
            c = _cam(cams, ip)
            p = c["paths"].setdefault(path_name, {"channel": ch, "bytes": 0, "files": 0,
                                                  "pending_bytes": 0, "kept": path_name in keep,
                                                  "configured": path_name in sources})
            for root, _d, files in os.walk(pdir):
                for fn in files:
                    if not fn.endswith(".mp4") or ".sync1080p." in fn:
                        continue
                    full = os.path.join(root, fn)
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    rel = os.path.relpath(full, REC_DIR).replace(os.sep, "/")
                    v = c["video"]
                    v["bytes"] += st.st_size
                    v["files"] += 1
                    p["bytes"] += st.st_size
                    p["files"] += 1
                    day = os.path.basename(root)
                    oldest = day if oldest is None or day < oldest else oldest
                    newest = day if newest is None or day > newest else newest
                    if now - st.st_mtime < SETTLE:
                        v["recording_bytes"] += st.st_size
                    elif path_name in keep:
                        v["kept_bytes"] += st.st_size
                        v["kept_files"] += 1
                    elif uploaded.get(rel) != st.st_size:
                        v["pending_bytes"] += st.st_size
                        v["pending_files"] += 1
                        p["pending_bytes"] += st.st_size

    # ── training images ──
    ds_state = _load(DS_STATE)
    for idx in glob.glob(os.path.join(DATASET_DIR, "*", "*", "*", "*", "index.jsonl")):
        rel_idx = os.path.relpath(idx, DATASET_DIR)
        parts = rel_idx.split(os.sep)            # <id>/<ip>/<fixed|ptz>/<date>/index.jsonl
        ip, lens = parts[1].replace("_", "."), parts[2]   # folder is 192_168_1_165
        c = _cam(cams, ip)
        im = c["images"]
        off = ds_state.get(rel_idx, 0)
        pos = 0
        try:
            with open(idx, "rb") as f:
                for raw in f:
                    pos += len(raw)
                    line = raw.replace(b"\0", b"").strip()
                    if not line.startswith(b"{"):
                        continue
                    try:
                        b = int(json.loads(line).get("bytes", 0) or 0)
                    except (ValueError, AttributeError):
                        continue
                    im["count"] += 1
                    im["bytes"] += b
                    im["zoom" if lens == "ptz" else "fixed"] += 1
                    if pos > off:
                        im["pending_count"] += 1
                        im["pending_bytes"] += b
        except OSError:
            continue

    du = shutil.disk_usage(SCRIPT_DIR if os.path.isdir(SCRIPT_DIR) else os.path.expanduser("~"))
    tot = {"video_bytes": 0, "video_files": 0, "video_pending_bytes": 0, "video_pending_files": 0,
           "video_kept_bytes": 0, "images": 0, "images_bytes": 0, "images_pending": 0,
           "images_pending_bytes": 0}
    for c in cams.values():
        v, im = c["video"], c["images"]
        tot["video_bytes"] += v["bytes"]
        tot["video_files"] += v["files"]
        tot["video_pending_bytes"] += v["pending_bytes"]
        tot["video_pending_files"] += v["pending_files"]
        tot["video_kept_bytes"] += v["kept_bytes"]
        tot["images"] += im["count"]
        tot["images_bytes"] += im["bytes"]
        tot["images_pending"] += im["pending_count"]
        tot["images_pending_bytes"] += im["pending_bytes"]
    return {
        "time": int(now),
        "disk": {"total": du.total, "used": du.used, "free": du.free},
        "cameras": sorted(cams.values(), key=lambda c: c["ip"]),
        "totals": tot,
        "video_days": [oldest, newest],
        "took_s": round(time.time() - t0, 2),
    }


if __name__ == "__main__":
    print(json.dumps(collect(), indent=1))
