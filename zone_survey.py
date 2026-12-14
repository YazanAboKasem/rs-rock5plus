#!/usr/bin/env python3
"""
RoadShield — zone_survey.py
===========================
Work-zone survey whenever the car stops.

For every camera on the car:
  1. Watch the fixed (wide) lens every few seconds. The car is "stopped"
     when consecutive frames barely change (passing traffic is filtered by a
     per-pixel median over the last frames).
  2. Once stopped on a scene not surveyed yet, send the fixed-lens frame to
     the dashboard (POST /api/surveillance/zone-survey/analyze). The server
     asks Claude and returns JSON: every cone / drum / barrier / arrow board /
     sign / worker / work vehicle with a pixel box, the taper start, the zone
     end, whether the closure runs on beyond the frame, lanes closed and a
     short description of the set-up.
  3. If there is a work zone and the camera has a zoom (PTZ) lens: aim it
     with the camera's own lens linkage at the taper start, the zone end and
     the signs/arrow boards, zoomed so the target fills part of the frame,
     and send each zoom frame too. When the diversion runs on out of view (a
     long taper) follow it: the reply's next_aim point in the zoom frame
     turns into the next pan/tilt, step by step, up to max_follow frames.
     Then a zoom ladder on the main target (taper start / next_aim / zone
     end): zooms from zoom_ladder not taken yet, low → high up to 25x, each
     frame re-centred on the target from the previous one, until the work
     zone has min_zoom_shots zoom frames (training data at many scales).
     The zoom lens then goes back where it was — or to Home (the dashboard's
     ⌂ button: lens linkage to the fixed lens's centre, 1x) when a frame
     showed only ground / nothing (view "ground" / "empty"). A dashboard
     operator moving the PTZ stops the survey at once; the zoom part waits
     only while someone is moving the lens (operator_quiet s since the last
     move), there is no longer a 15-min block.
     On start every zoom lens goes to Home.
  4. Watch the stopped scene: when it has really changed — even a little
     (cones moved, a sign added, the car moved a few metres) — and stays
     changed, survey again.

Every frame, its JSON and a copy with the tags drawn are kept in
    ~/rs-rock5plus/survey/<date>/<HHMMSS>_cam<octet>/
and uploaded (server → QNAP) to
    /share/Recordings/WorkZone-Survey/<date>/<vehicle>/          clean frame + JSON (training)
    /share/Recordings/WorkZone-Survey-Preview/<date>/<vehicle>/  *_tagged.jpg (people only)
named <vehicle>_<car>_<HHMMSS>-cam<octet>_<NN>_<what>.{jpg,json}.

Switches (dashboard → Zone Survey → Settings, read every minute; class Mode):
Claude tagger on/off, old collector (data_collector.py, run from here) on/off.
Tagging runs on the server with Claude on the admin's subscription: the frame
is queued (async=1) and the car polls /zone-survey/result/<job>.
A frame showing this truck's TMA raised (tma_state "closed") is tagged
tma_closed only and every camera of the car waits 5 minutes.

Local settings: ~/.roadshield/zone_survey.json, e.g. {"enabled": false}.
"""
import argparse
import datetime as dt
import getpass
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s [survey] %(levelname)s: %(message)s")
log = logging.getLogger("survey")

import requests  # noqa: E402

import data_collector as dc  # noqa: E402  (Camera: ISAPI snapshot / PTZ / lens linkage)
from device_identity import get_device_id  # noqa: E402

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SURVEY_DIR = os.path.join(SCRIPT_DIR, "survey")
SETTINGS_JSON = os.path.expanduser("~/.roadshield/zone_survey.json")
UPLOADED_JSON = os.path.expanduser("~/.roadshield/survey_uploaded.json")
REMOTE_DIR = "WorkZone-Survey"      # RecordingUploadController::SURVEY_DIR — clean frames + JSON (training)
PREVIEW_DIR = "WorkZone-Survey-Preview"   # ::SURVEY_PREVIEW_DIR — the same frames with the tags drawn (people only)

DEFAULTS = {
    "enabled": True,
    "check_interval": 4,         # s between fixed-lens looks
    "thumb": [96, 54],
    "still_diff": 4.0,           # median frame-to-frame mean abs diff below this = stopped
    "still_checks": 4,           # that many looks in a row (~16 s)
    "bg_frames": 5,              # per-pixel median over this many still frames = the scene without traffic
    "change_pixel": 25,          # a background pixel this different (0..255) has changed
    "change_pct": 1.5,           # % of pixels changed = new scene ("even a small change")
    "change_confirm": 3,         # looks in a row that agree it changed
    "min_resurvey": 600,         # s between surveys of one camera (cost: was 120)
    "max_per_day": 25,           # surveys per camera per day
    "retry_after_fail": 900,     # s before trying again when the server could not analyse
    "operator_quiet": 10,        # s since the last dashboard PTZ move = nobody is moving the lens
    "operator_wait": 60,         # s to wait for that before skipping the zoom part
    "home_on_start": True,       # zoom lens to Home when this starts (car/service start)
    "max_zoom_shots": 14,        # zoom frames per survey (each one is a Claude call, ~$0.08)
    "min_zoom_shots": 10,        # a work zone gets at least this many zoom frames (training data):
    "zoom_ladder": [2, 3, 4, 6, 8, 10, 12.5, 15, 18, 21, 25],   # the rest at these zooms, on the main target
    "max_follow": 3,             #   of which following a long diversion
    "max_targets": 2,            # signs/arrow boards aimed at besides taper start/end
    "target_fill": 0.3,          # zoom so a target box is this share of the frame width
    "point_zoom": 6,             # zoom for a point with no box (taper start, zone end)
    "min_zoom": 2, "max_zoom": 25,
    "max_link_zoom": 8,          # the lens linkage is good to ~1–4°: aimed from the fixed frame, zoom no further
                                 # (following a diversion from a zoom frame may go up to max_zoom)
    "hfov_1x": 55.1, "zoom_fov_exponent": 0.85,
    "zoom_vs_fixed": 0.55,       # zoom lens at 1x covers ~this share of the fixed frame's width
    "settle": 3.0, "settle_long_zoom": 5.0,
    "upload": True,
}
running = True


def settings() -> dict:
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_JSON) as f:
            s.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("Ignoring bad %s: %s", SETTINGS_JSON, e)
    return s


class Mode:
    """What runs on this car — the dashboard's Zone Survey Settings page
    (GET /api/surveillance/zone-survey/settings, read every minute):

      claude_enabled     surveys when a camera stops (frames tagged by Claude on the server)
      collector_enabled  the old automatic collector, data_collector.py (started/stopped here;
                         paused with SIGSTOP while a survey drives a zoom lens)

    Surveys also wait while the server says the tagger is capped / out of
    subscription usage (HTTP 429 with reset_at), and for tma_closed_pause_s
    (5 min) after a frame shows this truck's TMA raised (closed) — on every
    camera of the car."""

    CACHE = os.path.expanduser("~/.roadshield/zone_survey_mode.json")

    def __init__(self):
        self.lock = threading.Lock()
        self.claude = False
        self.collector = None          # unknown until the first answer (or the cached one)
        self.tma_pause = 300
        self.until = 0.0               # server said: no tagging before this
        self.why = ""
        self.tma_until = 0.0
        self.proc = None
        self.stopped = 0               # surveys holding the collector paused
        self.last_fetch = 0.0
        self.started = time.time()
        try:
            with open(self.CACHE) as f:
                c = json.load(f)
            self.cached = (bool(c.get("claude_enabled")), bool(c.get("collector_enabled", True)))
        except (OSError, ValueError):
            self.cached = None

    def surveys_allowed(self) -> bool:
        now = time.time()
        return self.claude and now >= self.until and now >= self.tma_until

    def hit(self, reset_ts, reason: str = ""):
        """The server refused to tag (429): no surveys until reset_at."""
        with self.lock:
            until = float(reset_ts) if reset_ts and float(reset_ts) > time.time() else time.time() + 3600
            if until > self.until + 60 or reason != self.why:
                log.warning("Tagging unavailable (%s) — surveys wait until %s UTC", reason or "?",
                            dt.datetime.fromtimestamp(until, dt.timezone.utc).strftime("%Y-%m-%d %H:%M"))
            self.until, self.why = until, reason

    def tma_closed(self, ip: str):
        with self.lock:
            if time.time() >= self.tma_until:
                log.info("%s: TMA closed (raised) — all surveys on this car wait %d s", ip, self.tma_pause)
            self.tma_until = time.time() + self.tma_pause

    def apply(self, claude: bool, collector: bool):
        if (claude, collector) != (self.claude, self.collector):
            log.info("Settings: Claude tagger %s, old collector %s", "ON" if claude else "off", "ON" if collector else "off")
        self.claude, self.collector = claude, collector

    def fetch(self, api):
        self.last_fetch = time.time()
        try:
            r = api.s.get(f"{api.url}/api/surveillance/zone-survey/settings", timeout=20)
            d = r.json()
            if r.status_code != 200 or not d.get("success"):
                return
        except (requests.RequestException, ValueError):
            return
        self.tma_pause = int(d.get("tma_closed_pause_s") or 300)
        self.apply(bool(d.get("claude_enabled")), bool(d.get("collector_enabled")))
        b = d.get("claude_blocked")
        if b and b.get("reason") in ("cap", "usage", "disabled"):
            self.hit(b.get("reset_at"), b.get("reason"))
        elif not b and self.why in ("cap", "usage", "disabled") and self.until > time.time():
            self.until, self.why = 0.0, ""          # lifted on the dashboard: survey again now
            log.info("Tagging available again")
        try:
            write(self.CACHE, json.dumps({"claude_enabled": self.claude, "collector_enabled": self.collector}).encode())
        except OSError:
            pass

    # ── the old collector ──
    @staticmethod
    def _foreign_collector() -> list[int]:
        """data_collector.py processes not started by us (e.g. by an older launcher)."""
        pids = []
        for pid in os.listdir("/proc"):
            if pid.isdigit() and int(pid) != os.getpid():
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as f:
                        argv = f.read().split(b"\0")
                    # a python process whose script is data_collector.py (not a shell whose command text mentions it)
                    if b"python" in os.path.basename(argv[0]) and any(a.endswith(b"data_collector.py") for a in argv[1:3]):
                        pids.append(int(pid))
                except OSError:
                    pass
        return pids

    def _collector_alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def start_collector(self):
        if self._collector_alive():
            return
        if self._foreign_collector():
            return                                  # someone else runs it; leave it alone
        try:
            self.proc = subprocess.Popen([sys.executable, os.path.join(SCRIPT_DIR, "data_collector.py")], cwd=SCRIPT_DIR,
                                         stdout=open("/tmp/data-collector.log", "a"), stderr=subprocess.STDOUT)
            log.info("data_collector.py started (pid %d)", self.proc.pid)
        except OSError as e:
            log.error("cannot start data_collector.py: %s", e)

    def stop_collector(self):
        if self._collector_alive():
            try:
                self.proc.send_signal(signal.SIGCONT)
            except OSError:
                pass
            self.proc.terminate()                 # the collector puts the PTZ back on SIGTERM
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            log.info("data_collector.py stopped")
        self.proc = None
        for pid in self._foreign_collector():      # switched off on the dashboard: also one an old launcher started
            if self.collector is False:
                try:
                    os.kill(pid, signal.SIGTERM)
                    log.info("data_collector.py (pid %d, not ours) stopped", pid)
                except OSError:
                    pass

    def hold_collector(self):
        """A survey is about to move a zoom lens: freeze the collector's PTZ patrols."""
        with self.lock:
            self.stopped += 1
            if self.stopped == 1 and self._collector_alive():
                try:
                    self.proc.send_signal(signal.SIGSTOP)
                    log.info("data_collector.py paused for the survey")
                except OSError:
                    pass

    def release_collector(self):
        with self.lock:
            self.stopped = max(0, self.stopped - 1)
            if self.stopped == 0 and self._collector_alive():
                try:
                    self.proc.send_signal(signal.SIGCONT)
                    log.info("data_collector.py resumed")
                except OSError:
                    pass

    def tick(self, api):
        """Called every second from main()."""
        if time.time() - self.last_fetch >= 60:
            self.fetch(api)
        if self.collector is None:
            if self.cached and time.time() - self.started > 120:      # server unreachable: last known settings
                self.apply(*self.cached)
            else:
                return
        if self.collector:
            self.start_collector()
        elif self._collector_alive() or self._foreign_collector():
            self.stop_collector()


MODE = Mode()


class Api:
    def __init__(self, url: str, token: str, device: str):
        self.url = url.rstrip("/")
        self.device = device
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})

    def analyze(self, jpeg: bytes, lens: str, zoom: float = 1, context: str = "") -> dict | None:
        """Queue the frame on the server (async=1) and poll for Claude's tags."""
        try:
            r = self.s.post(f"{self.url}/api/surveillance/zone-survey/analyze", timeout=60,
                            files={"image": ("frame.jpg", jpeg, "image/jpeg")},
                            data={"device_id": self.device, "lens": lens, "zoom": f"{zoom:g}",
                                  "context": context[:3900], "async": "1"})
            d = r.json()
            if r.status_code == 429:
                log.warning("analyze refused: %s", str(d.get("error", d))[:200])
                MODE.hit(d.get("reset_at"), d.get("reason", ""))
                return None
            if r.status_code != 202 or not d.get("job"):
                log.warning("analyze HTTP %s: %s", r.status_code, str(d.get("error", d))[:200])
                return None
            job = d["job"]
            deadline = time.time() + 420
            while time.time() < deadline and running:
                time.sleep(2)
                r = self.s.get(f"{self.url}/api/surveillance/zone-survey/result/{job}", timeout=30)
                if r.status_code == 202:
                    continue
                d = r.json()
                if r.status_code == 200 and d.get("success"):
                    res = d["result"]
                    log.info("analyze %s %gx: tma=%s work_zone=%s objects=%d ~$%.3f (today ~$%s/%s)", lens, zoom,
                             res.get("tma_state"), res.get("work_zone"), len(res.get("objects", [])),
                             d.get("cost_usd", 0), d.get("spent_today_usd"), d.get("cap_usd"))
                    return res
                log.warning("analyze job %s HTTP %s: %s", job, r.status_code, str(d.get("error", d))[:200])
                return None
            log.warning("analyze job %s: no result in time", job)
        except (requests.RequestException, ValueError) as e:
            log.warning("analyze failed: %s", e)
        return None


def thumb(jpeg: bytes, size):
    img = dc.decode(jpeg) if dc.load_image_libs() else None
    if img is None:
        return None
    g = dc.cv2.cvtColor(img, dc.cv2.COLOR_BGR2GRAY)
    return dc.cv2.resize(g, tuple(size), interpolation=dc.cv2.INTER_AREA).astype("int16")


DANGER_FLAGS = ("vehicle_inside_zone", "worker_outside_zone", "fallen", "out_of_line", "no_vest", "no_helmet", "unlit")


def draw(jpeg: bytes, res: dict) -> bytes | None:
    """The frame with the tags drawn on it (for people looking at the QNAP folder)."""
    if not dc.load_image_libs():
        return None
    img = dc.decode(jpeg)
    if img is None:
        return None
    cv2 = dc.cv2
    colours = {"light_pole": (255, 178, 127), "cone": (0, 140, 255), "drum": (0, 100, 255), "delineator": (0, 200, 255), "barrier": (255, 255, 255),
               "arrow_board": (0, 255, 255), "sign": (255, 255, 0), "worker": (0, 255, 0), "work_vehicle": (255, 0, 255),
               "tma_truck": (128, 128, 128), "other_vehicle": (0, 0, 255),
               "tma_closed": (214, 43, 255)}
    t = max(2, img.shape[1] // 900)
    for o in res.get("objects", []):
        b = o.get("box") or []
        if len(b) != 4:
            continue
        flags = [f for f in o.get("flags", []) if f != "lit"]
        bad = any(f in DANGER_FLAGS for f in flags)
        c = (68, 23, 255) if bad else colours.get(o.get("label"), (200, 200, 200))
        cv2.rectangle(img, (b[0], b[1]), (b[2], b[3]), c, t * 2 if bad else t)
        txt = o.get("label", "") + (f' "{o["text"]}"' if o.get("text") else "") + (" ! " + ",".join(flags) if flags else "")
        cv2.putText(img, txt, (b[0], max(15, b[1] - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.4 * t, c, t)
    for i, a in enumerate(res.get("alerts", [])[:6]):
        cv2.putText(img, "! " + a[:90], (10, 60 + i * 22 * t), cv2.FONT_HERSHEY_SIMPLEX, 0.5 * t, (82, 82, 255), t)
    np = dc.np
    line_col = {"solid_white": (255, 255, 255), "dashed_white": (220, 220, 220), "solid_yellow": (0, 215, 255),
                "dashed_yellow": (0, 180, 230), "temporary": (0, 120, 255), "road_edge": (160, 160, 160),
                "barrier_line": (0, 0, 255)}
    for l in res.get("lane_lines", []):
        pts = [p for p in l.get("points", []) if len(p) == 2]
        if len(pts) >= 2:
            c = line_col.get(l.get("type"), (200, 200, 200))
            if l.get("type", "").startswith("dashed"):
                for a, b in zip(pts, pts[1:]):        # dashed: draw every other tenth of each segment
                    for i in range(0, 10, 2):
                        p1 = (int(a[0] + (b[0] - a[0]) * i / 10), int(a[1] + (b[1] - a[1]) * i / 10))
                        p2 = (int(a[0] + (b[0] - a[0]) * (i + 1) / 10), int(a[1] + (b[1] - a[1]) * (i + 1) / 10))
                        cv2.line(img, p1, p2, c, t)
            else:
                cv2.polylines(img, [np.array(pts, dtype=np.int32)], False, c, t)
    lane_col = {"open": (0, 255, 0), "closed": (0, 0, 255), "shoulder": (180, 180, 180), "partly_closed": (0, 165, 255)}
    for ln in res.get("lanes", []):
        pts = [p for p in ln.get("centre", []) if len(p) == 2]
        if not pts:
            continue
        c = lane_col.get(ln.get("status"), (200, 200, 200))
        if len(pts) >= 2:
            cv2.polylines(img, [np.array(pts, dtype=np.int32)], False, c, max(1, t // 2))
        x, y = pts[0]
        lbl = f"L{ln.get('index')} {ln.get('status', '')}" + {"towards_camera": " v", "away_from_camera": " ^"}.get(ln.get("direction"), "")
        cv2.putText(img, lbl, (x - 20 * t, max(20, y - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.55 * t, c, t)
    for k, c in (("taper_start", (0, 0, 255)), ("zone_end", (255, 0, 0)), ("next_aim", (0, 255, 255))):
        p = res.get(k) or {}
        if p.get("visible"):
            cv2.circle(img, (p["x"], p["y"]), 12 * t, c, t)
            cv2.putText(img, k, (p["x"] + 14 * t, p["y"]), cv2.FONT_HERSHEY_SIMPLEX, 0.5 * t, c, t)
    txt = (res.get("setup") or "")[:160]
    cv2.putText(img, txt, (10, img.shape[0] - 15), cv2.FONT_HERSHEY_SIMPLEX, 0.45 * t, (255, 255, 255), t)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes() if ok else None


def write(path: str, data: bytes):
    with open(path + ".part", "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".part", path)


class Survey:
    """One survey of one camera: a folder, numbered frames, a summary."""

    def __init__(self, cam, api: Api):
        self.cam, self.api = cam, api
        now = dt.datetime.now()
        octet = cam.ip.rsplit(".", 1)[-1]
        self.folder = os.path.join(SURVEY_DIR, now.strftime("%Y-%m-%d"), f"{now:%H%M%S}_cam{octet}")
        os.makedirs(self.folder, exist_ok=True)
        self.n = 0
        self.frames = []
        self.started = now

    def frame(self, jpeg: bytes, lens: str, what: str, zoom: float = 1, pos=None, context: str = "") -> dict | None:
        res = self.api.analyze(jpeg, "zoom" if lens == "zoom" else "fixed", zoom, context)
        if not res:
            return None                           # not analysed (tagger off / capped / failing) → nothing is kept
        self.n += 1
        name = f"{self.n:02d}_{what}"
        write(os.path.join(self.folder, name + ".jpg"), jpeg)
        rec = {"file": name + ".jpg", "time": dt.datetime.now().isoformat(timespec="seconds"), "camera_ip": self.cam.ip,
               "lens": lens, "zoom": zoom, "ptz": pos, "what": what, "tags": res}
        write(os.path.join(self.folder, name + ".json"), json.dumps(rec, indent=1).encode())
        if res and res.get("tma_state") == "closed":
            MODE.tma_closed(self.cam.ip)          # the whole car waits (tma_closed_pause_s)
        if res:
            tagged = draw(jpeg, res)
            if tagged:
                write(os.path.join(self.folder, name + "_tagged.jpg"), tagged)
        self.frames.append(rec)
        return res

    def close(self, reason: str):
        if not self.frames:                       # no analysed frame → no survey folder at all
            shutil.rmtree(self.folder, ignore_errors=True)
            return
        summary = {"camera_ip": self.cam.ip, "started": self.started.isoformat(timespec="seconds"),
                   "finished": dt.datetime.now().isoformat(timespec="seconds"), "reason": reason,
                   "frames": [{k: f[k] for k in ("file", "lens", "zoom", "what")} | {
                       "work_zone": (f["tags"] or {}).get("work_zone"), "setup": (f["tags"] or {}).get("setup")}
                       for f in self.frames]}
        write(os.path.join(self.folder, "summary.json"), json.dumps(summary, indent=1).encode())


class OperatorTookOver(Exception):
    pass


class CapReached(Exception):
    pass


class UselessView(Exception):
    """A frame showed only ground / nothing: stop and send the zoom lens Home."""


class Watcher:
    """Per camera: stopped? new scene? → survey."""

    def __init__(self, c: dict, device: str, api: Api):
        self.cam = dc.Camera(c, device)
        self.api = api
        self.thumbs = []          # recent thumbs while still
        self.diffs = []
        self.ref_bg = None        # scene background at the last survey
        self.changed = 0
        self.last_survey = 0.0
        self.day_count = {}

    # ── geometry ──
    def fov(self, zoom: float, cfg) -> float:
        return cfg["hfov_1x"] / zoom ** cfg["zoom_fov_exponent"]

    def zoom_for(self, box_w_frac: float | None, cfg) -> float:
        """Zoom so a box box_w_frac of the fixed frame's width fills target_fill of the zoom frame."""
        if not box_w_frac:
            return cfg["point_zoom"]
        eff = cfg["target_fill"] * cfg["zoom_vs_fixed"] / max(box_w_frac, 1e-3)
        z = eff ** (1 / cfg["zoom_fov_exponent"]) if eff > 0 else 1
        return round(max(cfg["min_zoom"], min(cfg["max_link_zoom"], z)), 1)

    # ── PTZ helpers ──
    def check_operator(self, since: float):
        if dc.last_operator_ptz(self.cam.keys) >= since:
            raise OperatorTookOver()

    def operator_moving(self, cfg) -> bool:
        return time.time() - dc.last_operator_ptz(self.cam.keys) < cfg["operator_quiet"]

    def go_home(self, why: str) -> bool:
        """The dashboard's Home (⌂, camera-control.py): zoom lens to the
        fixed lens's centre with the camera's lens linkage, then 1x. Fallback:
        the collector's saved road home (ptz_home_<ip>.json), then preset 1."""
        ok = False
        if self.cam.has_ptz and self.cam.link_aim(0.5, 0.5, flip_y=False):
            pos = self.cam.ptz_settled(timeout=10)
            if pos:
                ok = self.cam.ptz_goto(pos["azimuth"], pos["elevation"], 10)
        if not ok and self.cam.home:
            ok = self.cam.ptz_goto(self.cam.home["azimuth"], self.cam.home["elevation"], 10)
        if not ok:
            try:
                r = requests.put(f"http://{self.cam.ip}/ISAPI/PTZCtrl/channels/1/presets/1/goto",
                                 auth=self.cam.auth, timeout=10)
                ok = r.status_code in (200, 204)
            except requests.RequestException:
                pass
        log.info("%s zoom lens → Home (%s): %s", self.cam.ip, why, "ok" if ok else "failed")
        return ok

    def settle(self, zoom, cfg):
        time.sleep(cfg["settle_long_zoom"] if zoom >= 12 else cfg["settle"])

    def aim_fixed_point(self, u: float, v: float, zoom: float, cfg, since: float):
        """Zoom lens onto (u, v) of the fixed frame via the lens linkage, then zoom. → position or None."""
        self.check_operator(since)
        if not self.cam.link_aim(u, v, flip_y=self.cam.link_flip_y):
            return None
        pos = self.cam.ptz_settled(timeout=10)
        if not pos:
            return None
        self.cam.ptz_goto(pos["azimuth"], pos["elevation"], int(round(zoom * 10)))
        self.settle(zoom, cfg)
        return self.cam.ptz_settled(timeout=10)

    def shoot(self, sv: Survey, what: str, zoom: float, pos, context: str, since: float):
        self.check_operator(since)
        if not MODE.surveys_allowed():
            raise CapReached()
        jpeg = self.cam.snapshot(dc.PTZ_CHANNEL)
        if not jpeg:
            return None
        r = sv.frame(jpeg, "zoom", what, zoom, pos, context)
        if r and r.get("view") in ("ground", "empty"):
            raise UselessView(f"zoom frame {what} shows {r['view']}")
        return r

    def zoom_ladder(self, sv, res, kept, W, H, shots, context, cfg, since):
        """Up to min_zoom_shots zoom frames: the main target at every zoom of
        zoom_ladder not shot yet (±0.6), low → high, re-centred each step on
        the target point the last frame returned."""
        if shots >= cfg["min_zoom_shots"]:
            return shots
        key, u, v = None, None, None
        for k in ("taper_start", "next_aim", "zone_end"):
            p = res.get(k) or {}
            if p.get("visible") and p["y"] / H < 0.85 and any(t[0] == k for t in kept) | (k == "next_aim"):
                key, u, v = k, p["x"] / W, p["y"] / H
                break
        if key is None and kept:
            key, u, v = kept[0][0], kept[0][1], kept[0][2]
        if key is None:
            return shots
        used = [f["zoom"] for f in sv.frames if f["lens"] == "zoom"]
        ladder = [z for z in cfg["zoom_ladder"] if z <= cfg["max_zoom"] and all(abs(z - x) > 0.6 for x in used)]
        need = min(cfg["min_zoom_shots"], cfg["max_zoom_shots"]) - shots
        if need < len(ladder):       # spread over the range, always up to the top zoom (25x)
            ladder = sorted({ladder[round(i * (len(ladder) - 1) / max(1, need - 1))] for i in range(need)})
        if not ladder:
            return shots
        pos = self.aim_fixed_point(u, v, ladder[0], cfg, since)
        if not pos:
            return shots
        zoom = ladder[0]
        for nz in ladder:
            if shots >= cfg["min_zoom_shots"] or shots >= cfg["max_zoom_shots"]:
                break
            if nz != zoom or not pos:
                self.check_operator(since)
                self.cam.ptz_goto(pos["azimuth"], pos["elevation"], int(round(nz * 10)))
                self.settle(nz, cfg)
                pos = self.cam.ptz_settled(timeout=10) or dict(pos, absoluteZoom=int(nz * 10))
                zoom = nz
            r = self.shoot(sv, f"zoom{zoom:g}x_ladder_{key}", zoom, pos, context, since)
            shots += 1
            p = (r or {}).get(key) if key in ("taper_start", "next_aim", "zone_end") else None
            if p and p.get("visible"):           # re-centre on the target for the next, tighter zoom
                w, h = r.get("image_size") or [2560, 1440]
                pan, tilt = dc.Camera.frame_to_angles(p["x"] / w, p["y"] / h, zoom, cfg)
                pos = dict(pos, azimuth=(pos["azimuth"] + round(pan * 10)) % 3600,
                           elevation=pos["elevation"] + round(tilt * 10))
        return shots

    # ── the survey ──
    def survey(self, fixed_jpeg: bytes, cfg):
        sv = Survey(self.cam, self.api)
        reason = "done"
        start_pos = None
        res = None
        held = False
        home = None          # reason to end at Home instead of where the lens was
        try:
            res = sv.frame(fixed_jpeg, "fixed", "fixed")
            if not res:
                reason = "fixed frame not analysed"
                return
            if res.get("tma_state") == "closed":
                reason = "TMA closed — nothing else looked for; surveys on this car wait"
                return
            if res.get("view") in ("ground", "empty"):
                reason = f"fixed frame shows {res['view']}"
                if not self.operator_moving(cfg):
                    home = reason
                return
            test_aim = os.environ.get("ZS_TEST_AIM")      # "u,v": exercise the zoom part with no work zone
            if test_aim:
                u, v = map(float, test_aim.split(","))
                res = dict(res, work_zone=True, taper_start={"visible": True, "x": int(u * res["image_size"][0]),
                                                             "y": int(v * res["image_size"][1])}, continues_far=True)
            if not res.get("work_zone"):
                reason = "no work zone"
                return
            if not self.cam.has_ptz:
                reason = "single-lens camera (no zoom lens)"
                return
            t_end = time.time() + cfg["operator_wait"]
            while self.operator_moving(cfg) and time.time() < t_end:
                time.sleep(2)
            if self.operator_moving(cfg):
                reason = "operator moving the PTZ — zoom part skipped"
                return
            since = time.time()
            MODE.hold_collector()                 # the old collector must not move the lenses meanwhile
            held = True
            start_pos = self.cam.ptz_settled(timeout=6)
            W, H = res.get("image_size") or [2560, 1440]
            context = f"Fixed wide lens: {res.get('setup', '')}"

            # targets: taper start, zone end, then the biggest signs / arrow boards
            targets = []
            for k in ("taper_start", "zone_end"):
                p = res.get(k) or {}
                if p.get("visible"):
                    targets.append((k, p["x"] / W, p["y"] / H, None))
            # safety first: an intruding vehicle / a worker outside the protected area gets the zoom before anything else
            for o in res.get("objects", []):
                if {"vehicle_inside_zone", "worker_outside_zone"} & set(o.get("flags", [])) and len(o.get("box", [])) == 4:
                    b = o["box"]
                    targets.insert(0, ("intrusion" if "vehicle_inside_zone" in o["flags"] else "worker_outside",
                                       (b[0] + b[2]) / 2 / W, (b[1] + b[3]) / 2 / H, (b[2] - b[0]) / W))
            boards = sorted([o for o in res.get("objects", []) if o.get("label") in ("arrow_board", "sign", "worker", "work_vehicle")],
                            key=lambda o: -(o["box"][2] - o["box"][0]) * (o["box"][3] - o["box"][1]))
            for o in boards[:cfg["max_targets"]]:
                b = o["box"]
                targets.append((o["label"], (b[0] + b[2]) / 2 / W, (b[1] + b[3]) / 2 / H, (b[2] - b[0]) / W))
            own = [o["box"] for o in res.get("objects", []) if o.get("label") == "tma_truck"]
            targets = [t for t in targets if not any(b[0] <= t[1] * W <= b[2] and b[1] <= t[2] * H <= b[3] for b in own)
                       and t[2] < 0.85]   # not on our own truck (its sign rack), not the bottom strip
            kept = []
            for t in targets:            # one shot for points that sit together
                if all(abs(t[1] - k[1]) > 0.03 or abs(t[2] - k[2]) > 0.03 for k in kept):
                    kept.append(t)

            shots = 0
            follow_from = None
            for what, u, v, bw in kept:
                if shots >= cfg["max_zoom_shots"]:
                    break
                zoom = self.zoom_for(bw, cfg)
                pos = self.aim_fixed_point(u, v, zoom, cfg, since)
                if not pos:
                    continue
                r = self.shoot(sv, f"zoom{zoom:g}x_{what}", zoom, pos, context, since)
                shots += 1
                if r and what == "taper_start":
                    follow_from = (r, pos, zoom)

            # a long diversion: follow it beyond the fixed lens's view / resolution
            if follow_from is None and (res.get("continues_far") or res.get("continues_left") or res.get("continues_right")):
                p = res.get("next_aim") or {}
                if p.get("visible"):
                    pos = self.aim_fixed_point(p["x"] / W, p["y"] / H, cfg["point_zoom"], cfg, since)
                    if pos and shots < cfg["max_zoom_shots"]:
                        r = self.shoot(sv, f"zoom{cfg['point_zoom']:g}x_far", cfg["point_zoom"], pos, context, since)
                        shots += 1
                        follow_from = (r, pos, cfg["point_zoom"]) if r else None
            steps = 0
            while follow_from and steps < cfg["max_follow"] and shots < cfg["max_zoom_shots"]:
                r, pos, zoom = follow_from
                if not r or not (r.get("continues_far") or r.get("continues_left") or r.get("continues_right")):
                    break
                w, h = r.get("image_size") or [2560, 1440]
                p = r.get("next_aim") or {}
                if p.get("visible"):
                    pan, tilt = dc.Camera.frame_to_angles(p["x"] / w, p["y"] / h, zoom, cfg)
                elif r.get("continues_left") or r.get("continues_right"):
                    pan, tilt = (0.6 if r.get("continues_right") else -0.6) * self.fov(zoom, cfg), 0
                else:
                    break
                if r.get("continues_far") and abs(pan) < self.fov(zoom, cfg) * 0.25:
                    zoom = min(cfg["max_zoom"], round(zoom * 1.6, 1))   # far and small: closer look
                az = pos["azimuth"] + round(pan * 10)
                el = pos["elevation"] + round(tilt * 10)
                self.check_operator(since)
                self.cam.ptz_goto(az, el, int(round(zoom * 10)))
                self.settle(zoom, cfg)
                npos = self.cam.ptz_settled(timeout=10) or {"azimuth": az % 3600, "elevation": el, "absoluteZoom": int(zoom * 10)}
                context = context + f"\nZoom {zoom:g}x step {steps + 1}: {(r.get('setup') or '')[:300]}"
                nr = self.shoot(sv, f"zoom{zoom:g}x_follow{steps + 1}", zoom, npos, context, since)
                shots += 1
                steps += 1
                follow_from = (nr, npos, zoom) if nr else None

            # zoom ladder: the same work zone at many zooms (training data)
            shots = self.zoom_ladder(sv, res, kept, W, H, shots, context, cfg, since)
        except UselessView as e:
            reason = str(e)
            home = reason
        except CapReached:
            reason = "tagging paused (TMA closed / cap / switched off)"
        except OperatorTookOver:
            reason = "operator took over the PTZ"
            start_pos = None          # leave the lens to the operator
        except Exception as e:      # never let one survey kill the watcher
            log.exception("%s survey failed", self.cam.ip)
            reason = f"error: {e}"
        finally:
            if home and self.cam.has_ptz and dc.last_operator_ptz(self.cam.keys) < (since if start_pos else time.time() - cfg["operator_quiet"]):
                self.go_home(home)
            elif start_pos:
                self.cam.ptz_goto(start_pos["azimuth"], start_pos["elevation"], start_pos["absoluteZoom"])
            if held:
                MODE.release_collector()
            sv.close(reason)
            log.info("%s survey %s: %d frames — %s", self.cam.ip, os.path.basename(sv.folder), len(sv.frames), reason)
        return res is not None

    # ── watching ──
    def tick(self, cfg):
        if not MODE.surveys_allowed():   # switched off / capped / TMA closed: no frames, no tagging
            self.thumbs, self.diffs, self.changed = [], [], 0
            return
        if not self.cam.detect_layout():
            return
        jpeg = self.cam.snapshot(self.cam.fixed_channel)
        if not jpeg:
            return
        th = thumb(jpeg, cfg["thumb"])
        if th is None:
            return
        np = dc.np
        if self.thumbs:
            d = float(np.abs(th - self.thumbs[-1]).mean())
            self.diffs = (self.diffs + [d])[-cfg["still_checks"]:]
        if len(self.diffs) < cfg["still_checks"] or sorted(self.diffs)[len(self.diffs) // 2] >= cfg["still_diff"]:
            # driving: start over once it stops
            self.thumbs = [th]
            self.changed = 0
            return
        self.thumbs = (self.thumbs + [th])[-cfg["bg_frames"]:]
        if len(self.thumbs) < cfg["bg_frames"]:
            return
        bg = np.median(np.stack(self.thumbs), axis=0)
        if self.ref_bg is not None:
            diff = bg - self.ref_bg
            diff = diff - np.median(diff)          # overall brightness drift (dusk, headlights) is not a change
            pct = float((np.abs(diff) > cfg["change_pixel"]).mean() * 100)
            self.changed = self.changed + 1 if pct >= cfg["change_pct"] else 0
            if self.changed < cfg["change_confirm"]:
                return
            log.info("%s scene changed (%.1f%% of the background) — surveying again", self.cam.ip, pct)
        if time.time() - self.last_survey < cfg["min_resurvey"]:
            return
        day = dt.date.today().isoformat()
        if self.day_count.get(day, 0) >= cfg["max_per_day"]:
            return
        self.day_count[day] = self.day_count.get(day, 0) + 1
        self.last_survey = time.time()
        self.ref_bg = bg
        self.changed = 0
        log.info("%s stopped — survey #%d today", self.cam.ip, self.day_count[day])
        if not self.survey(jpeg, cfg):
            # server/cap/network problem: try this scene again later, not every 2 min
            self.ref_bg = None
            self.last_survey = time.time() + cfg["retry_after_fail"] - cfg["min_resurvey"]
        self.thumbs, self.diffs = [], []     # look afresh after the survey

    def run(self):
        homed = not settings()["home_on_start"]
        t0 = time.time()
        while running:
            cfg = settings()
            if not homed and time.time() - t0 < 600:      # cameras may still be booting: keep trying 10 min
                try:
                    if self.cam.detect_layout():
                        homed = True
                        if self.cam.has_ptz and not self.operator_moving(cfg):
                            self.go_home("start")
                except Exception:
                    log.exception("%s home on start failed", self.cam.ip)
            if cfg["enabled"]:
                try:
                    self.tick(cfg)
                except Exception:
                    log.exception("%s watcher error", self.cam.ip)
            time.sleep(cfg["check_interval"])


class Uploader(threading.Thread):
    """survey/ → server (WorkZone-Survey/<date>/) → QNAP; remembers what was sent."""

    def __init__(self, url: str, token: str, server_id: str):
        super().__init__(daemon=True, name="survey-upload")
        self.url = url.rstrip("/") + "/api/surveillance/recordings/upload"
        self.token, self.server_id = token, server_id
        self.car = getpass.getuser()
        try:
            with open(UPLOADED_JSON) as f:
                self.done = set(json.load(f))
        except (OSError, ValueError):
            self.done = set()

    def save(self):
        os.makedirs(os.path.dirname(UPLOADED_JSON), exist_ok=True)
        with open(UPLOADED_JSON + ".part", "w") as f:
            json.dump(sorted(self.done), f)
        os.replace(UPLOADED_JSON + ".part", UPLOADED_JSON)

    def pending(self):
        out = []
        for root, _, files in os.walk(SURVEY_DIR):
            for fn in files:
                if fn.endswith((".jpg", ".json")):
                    rel = os.path.relpath(os.path.join(root, fn), SURVEY_DIR)
                    if rel not in self.done and rel.count(os.sep) == 2:
                        out.append(rel)
        # a survey folder is complete once summary.json is there
        return sorted(r for r in out if os.path.exists(os.path.join(SURVEY_DIR, os.path.dirname(r), "summary.json")))

    def run(self):
        s = requests.Session()
        s.headers["Authorization"] = f"Bearer {self.token}"
        while running:
            if not settings()["upload"]:
                time.sleep(60)
                continue
            todo = self.pending()
            if not todo:
                time.sleep(30)
                continue
            for rel in todo:
                if not running:
                    return
                date, sdir, fn = rel.split(os.sep)
                name = re.sub(r"[^A-Za-z0-9._-]", "_", f"{self.car}_{sdir.replace('_cam', '-cam')}_{fn}")
                try:
                    with open(os.path.join(SURVEY_DIR, rel), "rb") as f:
                        body = f.read()
                    r = s.post(self.url, timeout=120, files={"file": (name, body, "application/octet-stream")},
                               data={"jetson_name": self.server_id,
                                     "relative_path": f"{PREVIEW_DIR if fn.endswith('_tagged.jpg') else REMOTE_DIR}/{date}/{name}"})
                    if r.status_code == 200 and r.json().get("success"):
                        self.done.add(rel)
                        self.save()
                        continue
                    log.warning("upload %s: HTTP %s %s", rel, r.status_code, r.text[:150])
                except (OSError, requests.RequestException, ValueError) as e:
                    log.warning("upload %s failed: %s", rel, e)
                time.sleep(60)
                break


def main():
    global running
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--server-name", default=None)
    ap.add_argument("--once", metavar="CAMERA_IP", help="survey this camera once now (test) and exit")
    a = ap.parse_args()
    device = a.server_name or get_device_id()
    cams = dc.load_cameras()
    if not cams:
        log.error("No Hikvision cameras configured")
        return 1
    threading.Thread(target=dc.ensure_image_libs, daemon=True).start()
    api = Api(a.url, a.token, device)
    if a.once:
        dc.ensure_image_libs()
        w = Watcher(next(c for c in cams if c["ip"] == a.once), device, api)
        MODE.claude = True
        w.cam.detect_layout()
        jpeg = w.cam.snapshot(w.cam.fixed_channel)
        return 0 if jpeg and w.survey(jpeg, settings()) else 1
    Uploader(a.url, a.token, device).start()
    log.info("Work-zone survey for %s: %s → %s", device, ", ".join(c["ip"] for c in cams), SURVEY_DIR)
    threads = [threading.Thread(target=Watcher(c, device, api).run, daemon=True) for c in cams]
    for t in threads:
        t.start()

    def stop(*_):
        global running
        running = False
        dc.running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while running and any(t.is_alive() for t in threads):
        MODE.tick(api)
        time.sleep(1)
    MODE.stop_collector()
    return 0


if __name__ == "__main__":
    sys.exit(main())
