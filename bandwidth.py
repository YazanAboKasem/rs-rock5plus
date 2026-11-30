#!/usr/bin/env python3
"""
RoadShield — bandwidth.py
=========================
Shares the car's LTE uplink between live streaming and the background
uploads (recordings: auto_upload.py, training images: dataset_upload.py).

Live streaming always comes first; uploads get whatever is left:

  * Nobody watching live → uploads run at full speed.
  * Someone watching (HLS / WebRTC viewer, or an RTSP reader from outside
    the car — same rule the uploader used to pause on) → uploads keep
    going, paced by a token bucket whose rate adapts to the link
    (LEDBAT-style): every PROBE_EVERY seconds the TCP connect time to the
    dashboard server is measured. A connect has to pass the modem's uplink
    queue, so when uploads start crowding the link the RTT climbs above
    its idle baseline → the rate is halved at once; while the RTT stays
    near the baseline the rate creeps up again. The stream therefore never
    has to wait behind a queue of upload data, and spare capacity isn't
    wasted.

One Governor is shared by every uploader in the process, so their combined
rate is what's controlled. Uploaders send request bodies through
Governor.body(...), a file-like object that takes tokens before each read.
"""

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
RTT_MARGIN_MS = 60           # extra delay tolerated over baseline (…)
RTT_MARGIN_FACTOR = 1.5      # (… or this multiple of baseline, whichever is larger)
START_RATE = 40_000          # B/s when someone starts watching (~0.3 Mbps)
MIN_RATE = 8_000             # B/s floor — uploads never stop completely
MAX_RATE = 4_000_000         # B/s cap while someone watches
INCREASE = 16_000            # B/s added per calm probe
DECREASE = 0.5               # rate multiplier on a congested probe
READ_BLOCK = 16 * 1024       # bytes per paced read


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

    @staticmethod
    def _is_remote(rtype, session_id):
        try:
            s = requests.get(f"{MEDIAMTX_API}/v3/{REMOTE_CHECK_READER_TYPES[rtype]}/get/{session_id}",
                             timeout=2).json()
            host = s.get("remoteAddr", "").rsplit(":", 1)[0].strip("[]")
            return not (host.startswith("127.") or host == "::1")
        except Exception:
            return True  # can't tell → assume a real viewer, protect the live stream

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

    def _step(self, viewers, rtt):
        if rtt is not None:
            self._samples = (self._samples + [rtt])[-BASELINE_WINDOW:]
        base = min(self._samples) if self._samples else None
        self.rtt = rtt
        if viewers and not self.viewers:
            self.rate = START_RATE
            self.log.info(f"[bandwidth] live viewers ({viewers}) — uploads now share the link, stream first")
        elif not viewers and self.viewers:
            self.log.info("[bandwidth] no live viewers — uploads at full speed")
        self.viewers = viewers
        if not viewers:
            return
        congested = rtt is None or (base is not None and
                                    rtt > max(base + RTT_MARGIN_MS, base * RTT_MARGIN_FACTOR))
        with self._lock:
            if congested:
                self.rate = max(MIN_RATE, self.rate * DECREASE)
            else:
                self.rate = min(MAX_RATE, self.rate + INCREASE)
        if time.time() - self._last_log > 300:
            self._last_log = time.time()
            self.log.info(f"[bandwidth] sharing with live stream: upload limit {self.rate * 8 / 1e6:.2f} Mbps "
                          f"(rtt {rtt if rtt is None else round(rtt)} ms, idle {base if base is None else round(base)} ms)")

    # ── pacing ──
    def take(self, n):
        """Block until n bytes may be sent."""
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

    def body(self, payload: bytes):
        return _PacedBody(payload, self)

    def multipart(self, fields: dict, file_field: str, filename: str, content: bytes, ctype: str):
        """(paced body, headers) for a multipart/form-data POST."""
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                     f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode())
        payload = b"".join(parts) + content + f"\r\n--{boundary}--\r\n".encode()
        return self.body(payload), {"Content-Type": f"multipart/form-data; boundary={boundary}",
                                    "Content-Length": str(len(payload))}


class _PacedBody:
    """File-like request body: http.client reads it block by block, and each
    block waits for the governor's tokens."""

    def __init__(self, payload, gov):
        self._p, self._g, self._pos = payload, gov, 0

    def __len__(self):
        return len(self._p)

    def read(self, n=-1):
        if self._pos >= len(self._p):
            return b""
        n = READ_BLOCK if n is None or n < 0 else min(n, READ_BLOCK)
        self._g.take(n)
        block = self._p[self._pos:self._pos + n]
        self._pos += len(block)
        return block
