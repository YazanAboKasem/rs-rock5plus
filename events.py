#!/usr/bin/env python3
"""Vehicle event log — one plain-text line per thing that happened.

    ~/.roadshield/events.log   (on the NVMe, survives reboots and updates)

    2026-12-01 03:11:13 +04 | POWER     | on — booted 03:11:13; before: power cut or crash (last sign of life 02:11:09, no clean stop), had been up 3h22m
    2026-12-01 03:11:40 +04 | SERVICE   | start (code eca7d27)
    2026-12-01 03:11:55 +04 | INTERNET  | up 42s after boot — wwan0 10.159.98.159, ETISALAT lte, signal 100%
    2026-12-01 03:11:55 +04 | DASHBOARD | connected
    2026-12-01 03:12:30 +04 | CAMERA    | 192.168.1.166 connected 77s after boot (cam1, cam2)
    2026-12-01 03:40:02 +04 | STREAM    | start cam1_live (webRTCSession)
    2026-12-01 03:52:17 +04 | STREAM    | end cam1_live after 12m15s

Read it with `tail -n 100 ~/.roadshield/events.log`, or from the server with
`rs-fleet events <device_id> <lines>`.

Used two ways:
  * `python3 events.py monitor` — background watcher started by
    connect-to-server.sh: power-on and why the previous run ended, cameras,
    modem/internet, live viewers, clock jumps, service stop and its reason.
  * `import events; events.log("DASHBOARD", "connected")` from the other
    agents, and `events.stop_reason("...")` just before something restarts
    the service on purpose so the stop line says why.
  * `python3 events.py log KIND text…` from shell scripts.
"""
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime

DIR = os.path.expanduser("~/.roadshield")
LOG = os.path.join(DIR, "events.log")
STATE = os.path.join(DIR, "events_state.json")
REASON = os.path.join(DIR, "stop_reason.json")
MAX_BYTES = 5 * 1024 * 1024        # then events.log → events.log.1 → .2
KEEP = 2
REPO = os.path.dirname(os.path.abspath(__file__))
SERVER = ("controlroom.roadshield.ae", 443)
MEDIAMTX_API = "http://127.0.0.1:9997"


# ── writing ──────────────────────────────────────────────────────────────────

def log(kind: str, text: str) -> None:
    """Append one line; fsync so it survives a power cut a second later."""
    try:
        os.makedirs(DIR, exist_ok=True)
        line = f"{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %z')[:-2]} | {kind.upper():<9} | {' '.join(str(text).split())}\n"
        with open(LOG, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            if f.tell() > MAX_BYTES:
                for i in range(KEEP - 1, 0, -1):
                    if os.path.exists(f"{LOG}.{i}"):
                        os.replace(f"{LOG}.{i}", f"{LOG}.{i + 1}")
                os.replace(LOG, f"{LOG}.1")
                with open(LOG, "a", encoding="utf-8") as g:
                    g.write(line)
                    g.flush()
                    os.fsync(g.fileno())
                return
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        pass  # the event log must never break the agent calling it


def stop_reason(text: str) -> None:
    """Called right before this software restarts/stops the service itself."""
    _write_json(REASON, {"t": time.time(), "reason": text})


def _write_json(path, data):
    try:
        os.makedirs(DIR, exist_ok=True)
        tmp = path + ".part"
        with open(tmp, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        pass


def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


# ── helpers ──────────────────────────────────────────────────────────────────

def _hms(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "?"


def _dur(sec):
    sec = int(max(sec, 0))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m"


def _boot_time():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime "):
                return int(line.split()[1])
    return 0


def _run(cmd, timeout=8):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def _commit():
    return _run(["git", "-C", REPO, "rev-parse", "--short", "HEAD"]).strip() or "?"


def _cameras():
    """{ip: [camera keys]} from cameras_config.json."""
    out = {}
    try:
        with open(os.path.join(REPO, "cameras_config.json")) as f:
            for k, c in json.load(f).items():
                if c.get("ip"):
                    out.setdefault(c["ip"], []).append(k)
    except Exception:
        pass
    return out


def _ping(ip):
    try:
        return subprocess.run(["ping", "-c1", "-W1", ip], capture_output=True, timeout=3).returncode == 0
    except Exception:
        return False


def _tcp(host, port, timeout=4):
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except Exception:
        return False


def _modem():
    """Modem state via ModemManager (readable without root)."""
    kv = {}
    for line in _run(["mmcli", "-m", "any", "-K"], timeout=6).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip()] = v.strip()
    ip = ""
    for line in _run(["ip", "-4", "-o", "addr"]).splitlines():
        p = line.split()
        if len(p) > 3 and p[1].startswith(("wwan", "rmnet", "ppp", "usb")):
            ip = f"{p[1]} {p[3].split('/')[0]}"
    return {
        "state": kv.get("modem.generic.state", "no modem"),
        "tech": kv.get("modem.generic.access-technologies.value[1]", ""),
        "signal": kv.get("modem.generic.signal-quality.value", ""),
        "operator": kv.get("modem.3gpp.operator-name", ""),
        "ip": ip,
    }


def _modem_text(m):
    parts = [m["ip"] or "no modem IP", " ".join(x for x in (m["operator"], m["tech"]) if x and x != "--")]
    if m["signal"] and m["signal"] != "--":
        parts.append(f"signal {m['signal']}%")
    return ", ".join(p for p in parts if p)


def _viewers():
    """{path: reader type} of real live viewers (same rule as bandwidth.py)."""
    try:
        import requests
        from bandwidth import Governor
        items = requests.get(f"{MEDIAMTX_API}/v3/paths/list", timeout=2).json().get("items", [])
    except Exception:
        return None
    from bandwidth import VIEWER_READER_TYPES, REMOTE_CHECK_READER_TYPES
    out = {}
    for p in items:
        for r in p.get("readers", []):
            t = r.get("type")
            if t in VIEWER_READER_TYPES or (t in REMOTE_CHECK_READER_TYPES and Governor._is_remote(t, r.get("id"))):
                out.setdefault(p.get("name"), set()).add(t)
    return {k: ",".join(sorted(v)) for k, v in out.items()}


# ── monitor ──────────────────────────────────────────────────────────────────

class Monitor:
    TICK = 5

    def __init__(self):
        self.boot = _boot_time()
        self.started = time.time()
        self.cams = {}          # ip -> {"up": bool|None, "since": t, "fails": n}
        self.net = {"up": None, "since": time.time(), "fails": 0}
        self.modem = None
        self.streams = {}       # path -> {"since": t, "type": str, "gone": n}
        self.last_wall = time.time()
        self.last_mono = time.monotonic()
        self.stopping = False

    def after_boot(self):
        if time.time() - self.boot < 1800:
            return f"{_dur(time.time() - self.boot)} after boot"
        return f"{_dur(time.time() - self.started)} after service start"

    # power-on / service start, and how the previous run ended
    def start(self):
        prev = _read_json(STATE)
        reason = _read_json(REASON)
        if prev.get("boot") != self.boot:
            if not prev:
                before = "event log started on this car"
            elif prev.get("clean") and prev.get("kind") == "shutdown":
                before = f"clean shutdown/reboot at {_hms(prev.get('stopped'))}"
            elif prev.get("clean"):
                before = (f"service had stopped at {_hms(prev.get('stopped'))} ({prev.get('reason', '?')}); "
                          f"then the power went off (last sign of life {_hms(prev.get('alive'))})")
            else:
                before = (f"POWER CUT or crash — last sign of life {_hms(prev.get('alive'))}, no clean stop; "
                          f"had been up {_dur((prev.get('alive') or 0) - (prev.get('boot') or 0))}")
            log("POWER", f"on — booted {_hms(self.boot)}; before: {before}")
        elif prev and not prev.get("clean"):
            log("SERVICE", f"previous service run ended without a clean stop (killed or crashed), last sign of life {_hms(prev.get('alive'))}")
        if reason:
            try:
                os.remove(REASON)     # used by the previous stop (or stale)
            except OSError:
                pass
        log("SERVICE", f"start (code {_commit()})")
        self.save(clean=False)

    def save(self, clean, kind="", why=""):
        _write_json(STATE, {"boot": self.boot, "started": self.started, "alive": time.time(),
                            "clean": clean, "kind": kind, "reason": why,
                            "stopped": time.time() if clean else None})

    def stop(self, *_):
        if self.stopping:
            return
        self.stopping = True
        r = _read_json(REASON)
        state = _run(["systemctl", "is-system-running"], timeout=3).strip()
        fresh = r.get("reason") if r and time.time() - r.get("t", 0) < 120 else None
        if state == "stopping":
            why, kind = (f"{fresh} — " if fresh else "") + "system is shutting down / rebooting", "shutdown"
        else:
            why, kind = fresh or "stopped by systemd (manual stop/restart, or the main script exited)", "service"
        for path, s in self.streams.items():
            log("STREAM", f"end {path} after {_dur(time.time() - s['since'])} (service stopping)")
        log("SERVICE", f"stop — {why}; ran {_dur(time.time() - self.started)}")
        self.save(clean=True, kind=kind, why=why)
        os._exit(0)

    def check_cameras(self):
        cfg = _cameras()
        res = {}
        ths = [threading.Thread(target=lambda ip=ip: res.__setitem__(ip, _ping(ip))) for ip in cfg]
        for t in ths:
            t.start()
        for t in ths:
            t.join(4)
        for ip, keys in cfg.items():
            s = self.cams.setdefault(ip, {"up": None, "since": time.time(), "fails": 0})
            ok = res.get(ip, False)
            names = ", ".join(keys)
            if ok:
                s["fails"] = 0
                if s["up"] is not True:
                    if s["up"] is None:
                        log("CAMERA", f"{ip} connected {self.after_boot()} ({names})")
                    else:
                        log("CAMERA", f"{ip} back after {_dur(time.time() - s['since'])} down ({names})")
                    s.update(up=True, since=time.time())
            else:
                s["fails"] += 1
                if s["fails"] == 3 and s["up"] is not False:   # ~30 s without answer
                    if s["up"] is None:
                        log("CAMERA", f"{ip} NOT reachable since service start ({names})")
                    else:
                        log("CAMERA", f"{ip} LOST after {_dur(time.time() - s['since'])} up ({names})")
                    s.update(up=False, since=time.time())

    def check_net(self):
        m = _modem()
        if self.modem is not None:
            if m["state"] != self.modem["state"]:
                log("MODEM", f"{self.modem['state']} → {m['state']} ({_modem_text(m)})")
            elif m["ip"] and self.modem["ip"] and m["ip"] != self.modem["ip"]:
                log("MODEM", f"new IP {self.modem['ip']} → {m['ip']} (modem reconnected)")
        self.modem = m
        ok = _tcp(*SERVER) or _tcp("1.1.1.1", 53)
        s = self.net
        if ok:
            s["fails"] = 0
            if s["up"] is not True:
                what = f"up {self.after_boot()}" if s["up"] is None else f"back after {_dur(time.time() - s['since'])} down"
                log("INTERNET", f"{what} — {_modem_text(m)}")
                s.update(up=True, since=time.time())
        else:
            s["fails"] += 1
            if s["fails"] == 2 and s["up"] is not False:       # ~20 s
                what = "not available since service start" if s["up"] is None else f"DOWN after {_dur(time.time() - s['since'])} up"
                log("INTERNET", f"{what} — modem {m['state']}, {_modem_text(m)}")
                s.update(up=False, since=time.time())

    def check_streams(self):
        v = _viewers()
        if v is None:
            return
        now = time.time()
        for path, t in v.items():
            if path not in self.streams:
                log("STREAM", f"start {path} ({t})")
                self.streams[path] = {"since": now, "type": t, "gone": 0}
            self.streams[path]["gone"] = 0
        for path in list(self.streams):
            if path not in v:
                s = self.streams[path]
                s["gone"] += 1
                if s["gone"] >= 3:                             # ~15 s without a viewer
                    log("STREAM", f"end {path} after {_dur(now - s['since'] - 10)}")
                    del self.streams[path]

    def check_clock(self):
        wall, mono = time.time(), time.monotonic()
        jump = (wall - self.last_wall) - (mono - self.last_mono)
        if abs(jump) > 120:
            log("CLOCK", f"system clock jumped {'+' if jump > 0 else '-'}{_dur(abs(jump))} (NTP sync or RTC)")
            self.boot = _boot_time()
        self.last_wall, self.last_mono = wall, mono

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGHUP, self.stop)
        self.start()
        n = 0
        while True:
            for fn, every in ((self.check_clock, 1), (self.check_streams, 1), (self.check_cameras, 2),
                              (self.check_net, 2)):
                if n % every == 0:
                    try:
                        fn()
                    except Exception as e:
                        log("NOTE", f"event monitor: {fn.__name__} failed: {e}")
            if n % 6 == 0:
                self.save(clean=False)                          # last sign of life, every 30 s
            n += 1
            time.sleep(self.TICK)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "monitor":
        sys.path.insert(0, REPO)
        Monitor().run()
    elif len(sys.argv) >= 4 and sys.argv[1] == "log":
        log(sys.argv[2], " ".join(sys.argv[3:]))
    elif len(sys.argv) >= 3 and sys.argv[1] == "reason":
        stop_reason(" ".join(sys.argv[2:]))
    else:
        print(__doc__)
