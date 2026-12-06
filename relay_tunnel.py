#!/usr/bin/env python3
"""
RoadShield — relay_tunnel.py
============================
Keeps the live-stream relay link up for this car, with no per-car setup:

    car MediaMTX RTSP 127.0.0.1:8554  ──ssh -R──▶  server 127.0.0.1:<port>

The server's relay MediaMTX pulls a camera through that port only while
someone watches (sourceOnDemand), so an idle tunnel costs almost nothing.

The port is assigned by the server (GET /api/device-agent/relay-port), so a
newly registered car gets its relay on its first start. The key is the same
~/.roadshield/terminal_key that Access Terminal uses (registered on the
server by handle-device.sh).

Cars set up earlier by hand run the same tunnel as rs-relay-tunnel.service;
while that unit is active this script stays out of the way.

Usage (started by connect-to-server.sh):
    python3 relay_tunnel.py --url=https://controlroom.roadshield.ae --token=… --server-name=<device_id>
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request

KEY = os.path.expanduser("~/.roadshield/terminal_key")
LOG = "/tmp/relay-tunnel.log"
SSH_USER = "device-agent"

_child = None


def log(msg):
    try:
        with open(LOG, "a") as f:
            f.write(f"{time.strftime('%F %T')} [relay_tunnel] {msg}\n")
    except OSError:
        pass


def legacy_unit_active() -> bool:
    try:
        r = subprocess.run(["systemctl", "is-active", "rs-relay-tunnel.service"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() in ("active", "activating", "reloading")
    except Exception:
        return False


def fetch_port(url, token, dev):
    q = urllib.parse.urlencode({"jetson_id": dev})
    req = urllib.request.Request(f"{url.rstrip('/')}/api/device-agent/relay-port?{q}",
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.loads(r.read().decode() or "{}")
    port = int(d.get("port") or 0)
    host = d.get("host") or urllib.parse.urlparse(url).hostname
    return (port, host) if 1024 < port < 65536 else (0, host)


def _stop(*_):
    if _child and _child.poll() is None:
        _child.terminate()
        try:
            _child.wait(5)
        except Exception:
            _child.kill()
    sys.exit(0)


def main():
    global _child
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--server-name", required=True)
    a = ap.parse_args()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    wait = 5
    while True:
        if legacy_unit_active():
            time.sleep(300)          # rs-relay-tunnel.service already does this job
            continue
        if not os.path.isfile(KEY):
            log(f"no {KEY} yet — retry in 5 min")
            time.sleep(300)
            continue
        try:
            port, host = fetch_port(a.url, a.token, a.server_name)
        except Exception as e:
            log(f"relay-port request failed: {e}")
            time.sleep(60)
            continue
        if not port:
            log("server gave no relay port (device not registered / relay off) — retry in 5 min")
            time.sleep(300)
            continue
        log(f"opening tunnel 127.0.0.1:8554 -> {host} 127.0.0.1:{port}")
        started = time.time()
        with open(LOG, "a") as err:
            _child = subprocess.Popen(
                ["ssh", "-N", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                 "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
                 "-o", "TCPKeepAlive=yes", "-o", "IPQoS=lowdelay", "-i", KEY,
                 "-R", f"127.0.0.1:{port}:127.0.0.1:8554", f"{SSH_USER}@{host}"],
                stdout=subprocess.DEVNULL, stderr=err)
            rc = _child.wait()
        log(f"tunnel exited rc={rc} after {int(time.time() - started)}s")
        # back off only when it dies straight away (e.g. port still held by a dead session)
        wait = 5 if time.time() - started > 60 else min(wait * 2, 120)
        time.sleep(wait)


if __name__ == "__main__":
    main()
