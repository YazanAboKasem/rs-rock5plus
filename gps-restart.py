#!/usr/bin/python3
"""
Restart the GNSS engine of a Quectel EC25-style modem (run with sudo).

Used by gps_service.GpsReader when NMEA keeps arriving but the engine has had
no position fix for a while: on some boots the engine runs (AT+QGPS?=1, NMEA
flowing, satellites listed) yet never tracks a GPS satellite, and only an
engine restart (AT+QGPSEND then AT+QGPS=1) brings the fix back — seen on q8b2
2026-12-07 (no fix for 1.5 h in the open, fix 3 min after a restart).

ModemManager holds both AT ports (if02, if03) with TIOCEXCL, so the service
user cannot open them; root can (CAP_SYS_ADMIN bypasses TIOCEXCL), so this
talks to the secondary AT port (if03, which ModemManager barely uses) without
stopping ModemManager — the internet connection is not touched. AT+QGPSEND
does not delete the receiver's almanac/ephemeris (that is AT+QGPSDEL), so the
restart is warm. Installed root-owned by provision-device.sh to
/usr/local/lib/roadshield/gps-restart.py (a sudo rule on a file the service
user can edit would give it root).
"""
import glob
import os
import sys
import time

import serial

if os.geteuid() != 0:
    sys.exit("Run with sudo")

PORTS = ("if03", "if02")  # secondary AT port first, primary as fallback


def at(ser, cmd, wait=3.0):
    try:
        ser.reset_input_buffer()
    except serial.SerialException:
        pass
    ser.write((cmd + "\r\n").encode())
    resp = ""
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            resp += ser.read(ser.in_waiting or 1).decode(errors="ignore")
        except serial.SerialException:
            # ModemManager read the same bytes first ("readiness to read but
            # returned no data"): not fatal, keep waiting for our reply
            time.sleep(0.05)
        if "OK" in resp or "ERROR" in resp:
            break
    return " ".join(resp.split())


def query(ser, tries=4):
    """AT+QGPS? -> 1/0, or None. ModemManager also reads this port, so a reply
    can go to it instead of us: ask again until one arrives."""
    for _ in range(tries):
        r = at(ser, "AT+QGPS?", 1.5)
        if "+QGPS: 1" in r:
            return 1
        if "+QGPS: 0" in r:
            return 0
    return None


def main():
    errors = []
    for iface in PORTS:
        ports = sorted(glob.glob(f"/dev/serial/by-id/usb-Quectel_*-{iface}-port0"))
        if not ports:
            continue
        try:
            with serial.Serial(ports[0], 115200, timeout=0.5) as ser:
                before = query(ser)
                if before is None:
                    errors.append(f"{iface}: no reply")
                    continue
                stopped = None
                for _ in range(3):
                    at(ser, "AT+QGPSEND")
                    time.sleep(1)
                    stopped = query(ser)
                    if stopped == 0:
                        break
                started = None
                for _ in range(3):
                    at(ser, "AT+QGPS=1")
                    time.sleep(1)
                    started = query(ser)
                    if started == 1:
                        break
                print(f"{iface}: engine before={before} after QGPSEND={stopped} after QGPS=1={started}")
                return 0 if (stopped == 0 and started == 1) else 2
        except Exception as e:
            errors.append(f"{iface}: {e}")
    print("; ".join(errors) or "no Quectel AT port found", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
