#!/usr/bin/env python3
"""
RoadShield — perf_test.py  (Test Mode → "Performance")
======================================================
Full-power stress test of the car computer, built to answer one question:
**can this power supply carry the board at full load?**

Load is added in steps, so if the supply gives out we know at which load:
    baseline → 1 → 2 → 4 → 8 CPU cores → + RAM (memcpy + fill) → + NVMe (write/fsync/read)
    → everything together until the end.
Every 2 s one line is written (fsync'd, so it survives a power cut) to
~/.roadshield/perf/<request_id>.jsonl with:
    input voltage of the 12 V adapter (adp12v), system-rail voltage / current / power
    (system_power hwmon), hottest sensor, CPU clock (throttling), load, RAM, disk MB/s.
If the board loses power, camera-control.py notices on the next boot (state file with
another boot id) and reports the test as "power lost at <stage>".

Safety: stops at 100 °C (the SoC shuts itself off at 110 °C), and when the disk has
< 5 GB free. Workers run at nice 10 so streaming keeps priority. Temporary disk file
is removed at the end.

    python3 perf_test.py run <request_id> [duration_s=600] [stage_s=30]
"""

import glob
import json
import multiprocessing as mp
import os
import shutil
import signal
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".pylib"))
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

PERF_DIR = os.path.expanduser("~/.roadshield/perf")
STATE = os.path.join(PERF_DIR, "current.json")
DISK_FILE = os.path.join(PERF_DIR, "disk.tmp")
TEMP_ABORT = 100.0          # CPU/GPU/SoC zones
PMIC_ABORT = 125.0          # power-management ICs (pm*): their alarm reports in coarse steps; 2nd stage ≈125 °C
MIN_FREE_GB = 5
SAMPLE_S = 2


def rd(p, default=None):
    try:
        with open(p) as f:
            return f.read().strip()
    except OSError:
        return default


def boot_id():
    return rd("/proc/sys/kernel/random/boot_id", "")


def _write_json(path, obj):
    tmp = path + ".part"
    with open(tmp, "w") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ─── sensors ────────────────────────────────────────────────────────────────
def _hwmon(name):
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if rd(d + "/name") == name:
            return d
    return None


class Sensors:
    def __init__(self):
        self.sys = _hwmon("system_power")       # in0 mV, curr1 mA, power1 µW
        self.adp = _hwmon("adp12v_hwmon")       # in1 mV = 12 V adapter input
        self.zones = {}
        for z in glob.glob("/sys/class/thermal/thermal_zone*"):
            self.zones[rd(z + "/type", z)] = z + "/temp"
        self.ncpu = os.cpu_count() or 8
        self._cpu_prev = self._cpu_times()

    @staticmethod
    def _num(p, div=1.0):
        v = rd(p)
        try:
            return round(int(v) / div, 3)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _cpu_times():
        with open("/proc/stat") as f:
            v = [int(x) for x in f.readline().split()[1:]]
        return sum(v), v[3] + (v[4] if len(v) > 4 else 0)

    def read(self):
        s = {}
        if self.adp:
            s["vin"] = self._num(self.adp + "/in1_input", 1000)
        if self.sys:
            s["vsys"] = self._num(self.sys + "/in0_input", 1000)
            s["isys"] = self._num(self.sys + "/curr1_input", 1000)       # A
            s["psys"] = self._num(self.sys + "/power1_input", 1e6)       # W
        tmax, tname, pmax, pname = -1.0, "", -1.0, ""
        for n, p in self.zones.items():
            t = self._num(p, 1000)
            if t is None:
                continue
            if n.startswith("pm"):           # power ICs: heat here = current drawn through them
                if t > pmax:
                    pmax, pname = t, n
            elif t > tmax:
                tmax, tname = t, n
        s["tmax"], s["tzone"] = round(tmax, 1), tname
        if pmax >= 0:
            s["tpmic"], s["tpmic_zone"] = round(pmax, 1), pname
        fr = [self._num(f"/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq", 1000) for i in range(self.ncpu)]
        fr = [f for f in fr if f]
        if fr:
            s["fmin"], s["fmax"] = int(min(fr)), int(max(fr))
        tot, idle = self._cpu_times()
        pt, pi = self._cpu_prev
        self._cpu_prev = (tot, idle)
        s["cpu"] = round(100.0 * (1 - (idle - pi) / max(1, tot - pt)), 1)
        s["load"] = round(os.getloadavg()[0], 2)
        mi = {}
        with open("/proc/meminfo") as f:
            for l in f:
                k = l.split(":")[0]
                if k in ("MemTotal", "MemAvailable"):
                    mi[k] = int(l.split()[1]) // 1024
        s["mem_used"] = mi.get("MemTotal", 0) - mi.get("MemAvailable", 0)
        s["mem_total"] = mi.get("MemTotal", 0)
        return s


# ─── load workers ───────────────────────────────────────────────────────────
def _nice():
    try:
        os.nice(10)
    except OSError:
        pass


def cpu_worker(stop):
    _nice()
    try:
        import numpy as np
        a = np.random.rand(384, 384).astype(np.float32)
        b = np.random.rand(384, 384).astype(np.float32)
        while not stop.is_set():
            for _ in range(10):
                a @ b
    except ImportError:
        x = 1.0001
        while not stop.is_set():
            for _ in range(200000):
                x = x * 1.0000001 + 0.5
            x = 1.0001


def mem_worker(stop, mb):
    _nice()
    try:
        import numpy as np
        src = np.ones(mb * 1024 * 1024 // 8)
        dst = np.empty_like(src)
        while not stop.is_set():
            np.copyto(dst, src)
            src += 1.0
    except ImportError:
        buf = bytearray(mb * 1024 * 1024)
        while not stop.is_set():
            buf[:] = bytes(len(buf))


def mem_hold(stop, mb):
    _nice()
    blk = bytearray(mb * 1024 * 1024)
    for i in range(0, len(blk), 4096):     # touch every page → resident
        blk[i] = 1
    while not stop.is_set():
        for i in range(0, len(blk), 4096 * 64):
            blk[i] = (blk[i] + 1) & 0xFF
        time.sleep(1)


def disk_worker(stop, counter, size_mb):
    _nice()
    chunk = os.urandom(4 * 1024 * 1024)
    try:
        while not stop.is_set():
            with open(DISK_FILE, "wb") as f:
                for _ in range(size_mb // 4):
                    if stop.is_set():
                        break
                    f.write(chunk)
                    with counter[0].get_lock():
                        counter[0].value += len(chunk)
                f.flush()
                os.fsync(f.fileno())
            fd = os.open(DISK_FILE, os.O_RDONLY)
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)   # read from the NVMe, not the cache
                while not stop.is_set():
                    b = os.read(fd, 4 * 1024 * 1024)
                    if not b:
                        break
                    with counter[1].get_lock():
                        counter[1].value += len(b)
            finally:
                os.close(fd)
    finally:
        try:
            os.remove(DISK_FILE)
        except OSError:
            pass


# ─── test ───────────────────────────────────────────────────────────────────
def run(rid, duration, stage_s):
    os.makedirs(PERF_DIR, exist_ok=True)
    out_path = os.path.join(PERF_DIR, f"{rid}.jsonl")
    ncpu = os.cpu_count() or 8
    with open("/proc/meminfo") as f:
        avail = next(int(l.split()[1]) // 1024 for l in f if l.startswith("MemAvailable"))
    # leave ~900 MB for MediaMTX, camera-control, the OS
    ram_budget = max(256, avail - 900)
    copy_mb = min(512, ram_budget // 4)
    hold_mb = max(0, ram_budget - 2 * copy_mb * 2)
    free_gb = shutil.disk_usage(PERF_DIR).free / 1e9
    disk_mb = int(min(4096, max(256, (free_gb - MIN_FREE_GB - 2) * 1000 * 0.5)))

    cores = [c for c in (1, 2, 4, 8, 16) if c < ncpu] + [ncpu]
    stages = [("baseline", 0, False, False)] + [(f"cpu x{c}", c, False, False) for c in cores] \
        + [(f"cpu x{ncpu} + ram", ncpu, True, False), (f"cpu x{ncpu} + ram + disk", ncpu, True, True)]
    t0 = time.time()
    end = t0 + max(duration, stage_s * (len(stages) + 1))
    state = {"request_id": rid, "pid": os.getpid(), "boot_id": boot_id(), "started": t0, "end": end,
             "stage": "starting", "stages": [s[0] for s in stages] + ["full load"], "out": out_path,
             "ram_budget_mb": ram_budget, "disk_file_mb": disk_mb}
    _write_json(STATE, state)

    stop = mp.Event()
    procs, counters = [], (mp.Value("q", 0), mp.Value("q", 0))
    have = {"cpu": 0, "ram": False, "disk": False}
    sensors = Sensors()
    reason = "completed"
    out = open(out_path, "a", buffering=1)
    last_w = last_r = 0
    last_t = time.time()

    def emit(rec):
        out.write(json.dumps(rec) + "\n")
        out.flush()
        os.fsync(out.fileno())

    def ensure(n_cpu, ram, disk):
        while have["cpu"] < n_cpu:
            p = mp.Process(target=cpu_worker, args=(stop,), daemon=True); p.start(); procs.append(p); have["cpu"] += 1
        if ram and not have["ram"]:
            for _ in range(2):
                p = mp.Process(target=mem_worker, args=(stop, copy_mb), daemon=True); p.start(); procs.append(p)
            if hold_mb > 64:
                p = mp.Process(target=mem_hold, args=(stop, hold_mb), daemon=True); p.start(); procs.append(p)
            have["ram"] = True
        if disk and not have["disk"]:
            p = mp.Process(target=disk_worker, args=(stop, counters, disk_mb), daemon=True); p.start(); procs.append(p)
            have["disk"] = True

    def _sig(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _sig)

    emit({"t": round(t0, 1), "event": "start", "stages": state["stages"], "ncpu": ncpu,
          "ram_budget_mb": ram_budget, "disk_file_mb": disk_mb, "duration": int(end - t0),
          "sensors": {"vin": bool(sensors.adp), "sys": bool(sensors.sys)}})
    try:
        plan = [(t0 + i * stage_s, s) for i, s in enumerate(stages)]
        plan.append((t0 + len(stages) * stage_s, ("full load", ncpu, True, True)))
        idx = -1
        while time.time() < end:
            now = time.time()
            while idx + 1 < len(plan) and now >= plan[idx + 1][0]:
                idx += 1
                name, c, ram, disk = plan[idx][1]
                ensure(c, ram, disk)
                state["stage"], state["stage_idx"] = name, idx
                _write_json(STATE, state)
                emit({"t": round(now, 1), "event": "stage", "stage": name, "idx": idx})
            s = sensors.read()
            dt = max(0.5, now - last_t)
            w, r = counters[0].value, counters[1].value
            s["disk_w"] = round((w - last_w) / dt / 1e6, 1)
            s["disk_r"] = round((r - last_r) / dt / 1e6, 1)
            last_w, last_r, last_t = w, r, now
            s.update({"t": round(now, 1), "stage": state["stage"], "idx": idx})
            emit(s)
            if s["tmax"] >= TEMP_ABORT:
                reason = f"thermal stop {s['tmax']}°C ({s['tzone']})"
                break
            if s.get("tpmic", 0) >= PMIC_ABORT:
                reason = f"power-IC thermal stop {s['tpmic']}°C ({s['tpmic_zone']})"
                break
            if shutil.disk_usage(PERF_DIR).free / 1e9 < MIN_FREE_GB:
                reason = "stopped: disk almost full"
                break
            time.sleep(SAMPLE_S)
    except KeyboardInterrupt:
        reason = "stopped by user"
    finally:
        stop.set()
        for p in procs:
            p.join(3)
            if p.is_alive():
                p.kill()
        try:
            os.remove(DISK_FILE)
        except OSError:
            pass
        emit({"t": round(time.time(), 1), "event": "end", "reason": reason})
        out.close()
        summary = summarize(out_path, rid, reason)
        _write_json(os.path.join(PERF_DIR, f"{rid}.summary.json"), summary)
        try:
            os.remove(STATE)
        except OSError:
            pass


def summarize(path, rid, reason, power_lost=False):
    """Per-stage min input voltage / max power, and a verdict on the supply."""
    samples, start = [], {}
    try:
        with open(path) as f:
            for l in f:
                l = l.strip().strip("\x00")
                if not l:
                    continue
                try:
                    d = json.loads(l)
                except ValueError:
                    continue
                if d.get("event") == "start":
                    start = d
                elif "event" not in d:
                    samples.append(d)
    except OSError:
        pass
    per = {}
    for s in samples:
        st = per.setdefault(s.get("stage", "?"), {"n": 0})
        st["n"] += 1
        for k, fn in (("vin", min), ("vsys", min), ("psys", max), ("isys", max), ("tmax", max), ("tpmic", max),
                      ("fmax", max), ("disk_w", max), ("disk_r", max), ("mem_used", max), ("cpu", max)):
            v = s.get(k)
            if v is not None:
                st[k] = v if k not in st else fn(st[k], v)
    base = [s["vin"] for s in samples if s.get("stage") == "baseline" and s.get("vin")]
    vin_all = [s["vin"] for s in samples if s.get("vin")]
    p_all = [s["psys"] for s in samples if s.get("psys") is not None]
    v0 = round(sum(base) / len(base), 3) if base else (vin_all[0] if vin_all else None)
    vmin = min(vin_all) if vin_all else None
    sag = round(100 * (v0 - vmin) / v0, 1) if v0 and vmin else None
    last = samples[-1] if samples else {}
    if power_lost:
        verdict = "FAIL"
        note = f"the board lost power during “{last.get('stage', '?')}” — the supply cannot carry this load"
    elif sag is None:
        verdict, note = "UNKNOWN", "no input-voltage sensor on this board"
    elif sag <= 5:
        verdict, note = "PASS", f"input held within {sag}% under full load"
    elif sag <= 10:
        verdict, note = "MARGINAL", f"input dropped {sag}% under load — weak supply or thin wiring"
    else:
        verdict, note = "FAIL", f"input dropped {sag}% under full load (the board kept running) — supply or wiring too weak for full load"
    return {"request_id": rid, "reason": reason, "power_lost": power_lost, "verdict": verdict, "note": note,
            "vin_idle": v0, "vin_min": vmin, "sag_pct": sag,
            "psys_max": max(p_all) if p_all else None, "psys_idle": per.get("baseline", {}).get("psys"),
            "tmax": max((s.get("tmax", 0) for s in samples), default=None),
            "tpmic": max((s.get("tpmic", 0) for s in samples), default=None),
            "fmax_load": min((s["fmax"] for s in samples if s.get("fmax") and s.get("cpu", 0) > 80), default=None),
            "last_stage": last.get("stage"), "samples": len(samples),
            "duration_s": int(samples[-1]["t"] - samples[0]["t"]) if len(samples) > 1 else 0,
            "stages": per, "ncpu": start.get("ncpu")}


def stale_state():
    """After a reboot: the test that was running when power went away (or None)."""
    st = None
    try:
        with open(STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    if st.get("boot_id") == boot_id():
        try:
            os.kill(int(st.get("pid", 0)), 0)
            return None                 # still running in this boot
        except (OSError, ValueError):
            pass
        reason, lost = "test process died", False
    else:
        reason, lost = "board restarted during the test", True
    rid = st.get("request_id", "unknown")
    summary = summarize(st.get("out", os.path.join(PERF_DIR, f"{rid}.jsonl")), rid, reason, power_lost=lost)
    _write_json(os.path.join(PERF_DIR, f"{rid}.summary.json"), summary)
    try:
        os.remove(STATE)
    except OSError:
        pass
    try:
        os.remove(DISK_FILE)
    except OSError:
        pass
    return summary


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "run":
        mp.set_start_method("fork")
        run(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 600, int(sys.argv[4]) if len(sys.argv) > 4 else 30)
    else:
        print(__doc__)
