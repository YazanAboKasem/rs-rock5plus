#!/usr/bin/env python3
"""
RoadShield — bandwidth.py
=========================
Shares the car's LTE uplink between live streaming and the background
uploads (recordings: auto_upload.py, training images: dataset_upload.py).

Live streaming always comes first; uploads get whatever is left:

  * Nobody watching live → uploads run at full speed.
  * Someone watching (HLS / WebRTC viewer, or an RTSP reader from outside
    the car) → uploads keep going, paced by a token bucket. Its target is
    a reservation, not a guess:
        target = link capacity × CAP_SHARE − stream rate × STREAM_HEADROOM − SAFETY
    where the stream rate is what MediaMTX actually sends to the viewers
    (bytesSent of the HLS muxers / WebRTC / remote RTSP sessions) and the
    link capacity is the highest total modem uplink seen in the last
    CAP_WINDOW probes taken while nobody watched (uploads at full speed —
    samples taken while throttled would make it shrink), raised by 5 % after
    every CAP_PROBE_AFTER calm probes at the target, cut back on congestion. The RTT to the
    dashboard server is still probed every PROBE_EVERY s: only a *severe*
    jump (LTE latency is always high and noisy, the old ±60 ms rule kept
    uploads at ~0.16 Mbps) cuts the rate, which then climbs back towards
    the target.

Everything is recorded to ~/.roadshield/bandwidth.jsonl (one line every
PROBE_EVERY s while someone watches, every IDLE_LOG_EVERY s otherwise) so
the shares can be reviewed and tuned: stream / upload / total modem uplink,
the limit and its target, capacity estimate, RTT, viewers per path.

One Governor is shared by every uploader in the process, so their combined
rate is what's controlled. Uploaders send request bodies through
Governor.body(...), a file-like object that takes tokens before each read.
"""

import json
import os
import socket
import threading
import time
import uuid
from urllib.parse import urlparse

import requests

MEDIAMTX_API = "http://127.0.0.1:9997"
VIEWER_READER_TYPES = {"hlsMuxer", "webRTCSession"}
REMOTE_CHECK_READER_TYPES = {"rtspSession": "rtspsessions", "rtspsSession": "rtspssessions"}

PROBE_EVERY = 2.0            # s between RTT probes / viewer checks
BASELINE_WINDOW = 150        # probes (≈5 min) over which the idle RTT minimum is kept
# Severe congestion only (LTE RTT is noisy; the old +60 ms / ×1.5 rule throttled
# uploads to ~0.16 Mbps while a 2 Mbps stream used a 25–30 Mbps link):
RTT_MARGIN_MS = 300          # extra delay tolerated over baseline (…)
RTT_MARGIN_FACTOR = 2.5      # (… or this multiple of baseline, whichever is larger)
CAP_WINDOW = 900             # probes (≈30 min, nobody watching) over which max total uplink = capacity
CAP_PROBE_AFTER = 15         # calm probes at the target before trying a bit more (while watching)
CAP_PROBE_STEP = 1.05        # capacity multiplier per successful probe (up to ×1.5)
CAP_DEFAULT = 1_250_000      # B/s (10 Mbps) until a real capacity has been seen
CAP_SHARE = 0.5              # fraction of the capacity (stream + uploads) used while someone watches;
                             # 0.85 let video uploads jump to 18 Mbps on a 23 Mbps link (q8b7, 2026-12-01)
STREAM_HEADROOM = 1.5        # stream rate × this is reserved for the stream
SAFETY = 62_500              # B/s (0.5 Mbps) always left free on top
START_RATE = 125_000         # B/s (1 Mbps) when someone starts watching
MIN_RATE = 32_000            # B/s (0.25 Mbps) floor — uploads never stop completely
MAX_RATE = 6_000_000         # B/s cap while someone watches
RAMP_STEP = 16_000           # B/s added per calm probe while below the target
DECREASE = 0.6               # rate multiplier on a severely congested probe
READ_BLOCK = 16 * 1024       # bytes per paced read
LOG_FILE = os.path.expanduser("~/.roadshield/bandwidth.jsonl")
LOG_MAX_BYTES = 20 * 1024 * 1024
IDLE_LOG_EVERY = 30          # s between log lines when nobody watches


class Governor:
    def __init__(self, laravel_url, log):
        u = urlparse(laravel_url)
        self.host = u.hostname
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.log = log
        self.viewers = None          # description string while someone watches
        self.rate = START_RATE
        self.rtt = None
        self._samples = []
        self._tx_samples = []        # total modem uplink B/s per unthrottled probe (capacity)
        self._cap_bonus = 1.0        # learnt while watching: >1 after calm probes, <1 after congestion
        self._calm = 0
        self._sent = {}              # uploader kind -> bytes taken through the governor
        self._prev = None            # previous counters for rate computation
        self._last_jsonl = 0
        self._tokens = 0.0
        self._last = time.monotonic()
        self._lock = threading.Lock()
        self._last_log = 0
        threading.Thread(target=self._loop, daemon=True, name="bw-governor").start()

    # ── live viewers (moved here from auto_upload.py) ──
    def live_viewers(self):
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
        return ", ".join(watching) if watching else None

    def stream_bytes(self):
        """{path: bytes sent so far to live viewers} from MediaMTX (None if down)."""
        out = {}
        try:
            for m in requests.get(f"{MEDIAMTX_API}/v3/hlsmuxers/list", timeout=2).json().get("items", []):
                out[m.get("path")] = out.get(m.get("path"), 0) + int(m.get("bytesSent", 0))
            for w in requests.get(f"{MEDIAMTX_API}/v3/webrtcsessions/list", timeout=2).json().get("items", []):
                out[w.get("path")] = out.get(w.get("path"), 0) + int(w.get("bytesSent", 0))
            for r in requests.get(f"{MEDIAMTX_API}/v3/rtspsessions/list", timeout=2).json().get("items", []):
                if r.get("state") == "read" and self._remote_session(r):
                    out[r.get("path")] = out.get(r.get("path"), 0) + int(r.get("bytesSent", 0))
        except Exception:
            return None
        return out

    @staticmethod
    def _modem_tx():
        """Total bytes sent by the LTE modem interface."""
        try:
            for name in sorted(os.listdir("/sys/class/net")):
                if name.startswith(("wwan", "rmnet", "ppp")):
                    with open(f"/sys/class/net/{name}/statistics/tx_bytes") as f:
                        return int(f.read())
        except Exception:
            pass
        return None

    @staticmethod
    def _is_remote(rtype, session_id):
        try:
            s = requests.get(f"{MEDIAMTX_API}/v3/{REMOTE_CHECK_READER_TYPES[rtype]}/get/{session_id}",
                             timeout=2).json()
            return Governor._remote_session(s)
        except Exception:
            return True  # can't tell → assume a real viewer, protect the live stream

    @staticmethod
    def _remote_session(s):
        """A reader that sends over LTE: a non-local address, or the dashboard relay pulling through the
        reverse SSH tunnel (arrives from 127.0.0.1, tagged ?rs=relay in the relay's source URL)."""
        if "rs=relay" in (s.get("query") or ""):
            return True
        host = s.get("remoteAddr", "").rsplit(":", 1)[0].strip("[]")
        return not (host.startswith("127.") or host == "::1")

    # ── RTT probe ──
    def _probe(self):
        t0 = time.monotonic()
        try:
            with socket.create_connection((self.host, self.port), timeout=3):
                pass
            return (time.monotonic() - t0) * 1000
        except OSError:
            return None

    def _loop(self):
        while True:
            try:
                viewers = self.live_viewers()
                rtt = self._probe()
                self._step(viewers, rtt)
            except Exception as e:
                self.log.warning(f"[bandwidth] {e}")
            time.sleep(PROBE_EVERY)

    def _rates(self):
        """B/s since the previous call: stream per path, modem total, uploads per kind."""
        now = time.monotonic()
        cur = {"t": now, "stream": self.stream_bytes(), "tx": self._modem_tx(), "sent": dict(self._sent)}
        prev = self._prev
        if prev and now - prev["t"] < 0.5:
            return None                      # too soon: keep the older reference
        self._prev = cur
        if not prev:
            return None
        dt = now - prev["t"]
        stream = {}
        if cur["stream"] is not None and prev["stream"] is not None:
            for path, b in cur["stream"].items():
                d = b - prev["stream"].get(path, b)   # new muxer: count from next probe
                if d > 0:
                    stream[path] = d / dt
        tx = (cur["tx"] - prev["tx"]) / dt if cur["tx"] is not None and prev["tx"] is not None \
            and cur["tx"] >= prev["tx"] else None
        up = {k: (v - prev["sent"].get(k, 0)) / dt for k, v in cur["sent"].items()}
        return {"stream": stream, "tx": tx, "up": up}

    def _step(self, viewers, rtt):
        if rtt is not None:
            self._samples = (self._samples + [rtt])[-BASELINE_WINDOW:]
        base = min(self._samples) if self._samples else None
        self.rtt = rtt
        r = self._rates() or {"stream": {}, "tx": None, "up": {}}
        if r["tx"] is not None and not viewers and not self.viewers:
            self._tx_samples = (self._tx_samples + [r["tx"]])[-CAP_WINDOW:]
        cap = max(max(self._tx_samples, default=0), CAP_DEFAULT) * self._cap_bonus
        stream = sum(r["stream"].values())
        target = max(MIN_RATE, min(MAX_RATE, cap * CAP_SHARE - stream * STREAM_HEADROOM - SAFETY))
        if viewers and not self.viewers:
            self.rate = min(START_RATE, target)
            self.log.info(f"[bandwidth] live viewers ({viewers}) — uploads now share the link, stream first")
        elif not viewers and self.viewers:
            self.log.info("[bandwidth] no live viewers — uploads at full speed")
        self.viewers = viewers
        congested = False
        if viewers:
            congested = rtt is None or (base is not None and
                                        rtt > max(base + RTT_MARGIN_MS, base * RTT_MARGIN_FACTOR))
            if congested:
                self._calm = 0
                self._cap_bonus = max(0.5, self._cap_bonus * 0.9)
            elif self.rate >= target * 0.98:
                self._calm += 1
                if self._calm >= CAP_PROBE_AFTER:
                    self._calm = 0
                    self._cap_bonus = min(1.2, self._cap_bonus * CAP_PROBE_STEP)
            with self._lock:
                if congested:
                    self.rate = max(MIN_RATE, self.rate * DECREASE)
                elif self.rate < target:
                    self.rate = min(target, self.rate + RAMP_STEP)   # gradual: ~1 Mbps per 16 s
                else:
                    self.rate = target
        self._record(viewers, r, stream, cap, target, rtt, base, congested)
        if not viewers:
            return
        if time.time() - self._last_log > 300:
            self._last_log = time.time()
            self.log.info(f"[bandwidth] sharing with live stream: upload limit {self.rate * 8 / 1e6:.2f} Mbps "
                          f"(rtt {rtt if rtt is None else round(rtt)} ms, idle {base if base is None else round(base)} ms)")

    def _record(self, viewers, r, stream, cap, target, rtt, base, congested):
        """One JSON line for later review of the shares (see module docstring)."""
        now = time.time()
        if not viewers and now - self._last_jsonl < IDLE_LOG_EVERY:
            return
        self._last_jsonl = now
        kbps = lambda b: None if b is None else round(b * 8 / 1000)
        line = {
            "t": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "viewers": viewers or "",
            "stream_kbps": kbps(stream),
            "stream_paths": {p: kbps(b) for p, b in sorted(r["stream"].items())},
            "upload_kbps": {k: kbps(v) for k, v in sorted(r["up"].items())},
            "modem_tx_kbps": kbps(r["tx"]),
            "limit_kbps": kbps(self.rate) if viewers else None,
            "target_kbps": kbps(target) if viewers else None,
            "cap_kbps": kbps(cap),
            "cap_bonus": round(self._cap_bonus, 2),
            "rtt_ms": None if rtt is None else round(rtt),
            "rtt_base_ms": None if base is None else round(base),
            "congested": congested,
        }
        try:
            os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            with open(LOG_FILE, "a") as f:
                f.write(json.dumps(line, separators=(",", ":")) + "\n")
        except Exception:
            pass

    # ── pacing ──
    def take(self, n, kind="upload"):
        """Block until n bytes may be sent (and count them per uploader kind)."""
        self._sent[kind] = self._sent.get(kind, 0) + n
        while True:
            if not self.viewers:
                return
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self._tokens + (now - self._last) * self.rate, self.rate * 0.5 + n)
                self._last = now
                if self._tokens >= n:
                    self._tokens -= n
                    return
                wait = (n - self._tokens) / self.rate
            time.sleep(min(wait, 0.5))

    def body(self, payload: bytes, kind="upload"):
        return _PacedBody(payload, self, kind)

    def multipart(self, fields: dict, file_field: str, filename: str, content: bytes, ctype: str,
                  kind="upload"):
        """(paced body, headers) for a multipart/form-data POST."""
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                     f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode())
        payload = b"".join(parts) + content + f"\r\n--{boundary}--\r\n".encode()
        return self.body(payload, kind), {"Content-Type": f"multipart/form-data; boundary={boundary}",
                                    "Content-Length": str(len(payload))}


class _PacedBody:
    """File-like request body: http.client reads it block by block, and each
    block waits for the governor's tokens."""

    def __init__(self, payload, gov, kind="upload"):
        self._p, self._g, self._pos, self._kind = payload, gov, 0, kind

    def __len__(self):
        return len(self._p)

    def read(self, n=-1):
        if self._pos >= len(self._p):
            return b""
        n = READ_BLOCK if n is None or n < 0 else min(n, READ_BLOCK)
        self._g.take(n, self._kind)
        block = self._p[self._pos:self._pos + n]
        self._pos += len(block)
        return block
