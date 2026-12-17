#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
cube_guard.py - small housekeeping service for the Cube J1.

1. NTP: the stock tlsdated points at a NextDrive host that no longer exists,
   so the clock is never corrected. This sets the clock from the NTP server
   in config.json ("ntp_server", no default: empty = clock sync off) at
   start and hourly.
2. adb watchdog: the Cube's adbd handles one TCP client at a time and stops
   answering when a PC leaves a stale connection behind (seen by hals5412,
   enkunkun and nekomami-create). If adbd does not answer three probes in a
   row (30 min), only adbd is restarted (at most every 30 min).

Python 2.7 standard library only.
"""

from __future__ import print_function

import json
import os
import socket
import struct
import sys
import threading
import time
import traceback

CONFIG_PATH = "/data/local/config.json"
LOG_PATH = "/data/local/cube_guard.log"
LOG_MAX = 300000

NTP_DEFAULT_SERVER = ""              # set "ntp_server" in config.json
NTP_EPOCH_DELTA = 2208988800          # 1900-01-01 -> 1970-01-01
NTP_INTERVAL = 3600
NTP_RETRY = 300
NTP_STEP_THRESHOLD = 60.0            # seconds; smaller offsets are only logged

ADB_INTERVAL = 600
ADB_FAILURES = 3
ADB_COOLDOWN = 1800

_lock = threading.Lock()

# The Cube keeps UTC; logs are written in Japan time (fixed, by the owner's
# choice). A POSIX TZ string needs no tzdata on the device.
TZ_JST = "JST-9"


def use_jst():
    os.environ["TZ"] = TZ_JST
    if hasattr(time, "tzset"):
        time.tzset()



def log(msg):
    line = "[{}] {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    with _lock:
        try:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX:
                os.rename(LOG_PATH, LOG_PATH + ".1")
            with open(LOG_PATH, "a") as f:
                f.write(line)
        except Exception:
            sys.stderr.write(line)


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception as e:
        log("config.json unreadable ({}); using defaults".format(e))
        return {}


# ---------------------------------------------------------------------------
# SNTP (RFC 4330 client)
# ---------------------------------------------------------------------------

def ntp_request(now):
    """48-byte client request; the transmit timestamp is echoed back by the
    server in the originate field, which lets us reject stray packets."""
    sec = int(now) + NTP_EPOCH_DELTA
    frac = int((now - int(now)) * (1 << 32)) & 0xFFFFFFFF
    pkt = bytearray(48)
    pkt[0] = (0 << 6) | (4 << 3) | 3          # LI=0, VN=4, Mode=3 (client)
    pkt[40:48] = bytearray(struct.pack(">II", sec, frac))
    return pkt


def _ts(data, off):
    sec, frac = struct.unpack(">II", bytes(bytearray(data[off:off + 8])))
    return sec - NTP_EPOCH_DELTA + frac / float(1 << 32)


def ntp_offset(request, reply, t4):
    """Validate a reply and return (offset_seconds, stratum).
    Raises ValueError for anything that must not be trusted."""
    reply = bytearray(reply)
    if len(reply) < 48:
        raise ValueError("short reply")
    li, mode, stratum = reply[0] >> 6, reply[0] & 7, reply[1]
    if mode != 4:
        raise ValueError("not a server reply (mode {})".format(mode))
    if li == 3 or stratum == 0 or stratum > 15:
        raise ValueError("server not synchronised (LI={}, stratum={})".format(li, stratum))
    if bytes(reply[24:32]) != bytes(bytearray(request)[40:48]):
        raise ValueError("originate timestamp mismatch")
    t1 = _ts(request, 40)
    t2 = _ts(reply, 32)
    t3 = _ts(reply, 40)
    if t3 <= 0:
        raise ValueError("empty transmit timestamp")
    return ((t2 - t1) + (t3 - t4)) / 2.0, stratum


def ntp_query(server, timeout=5):
    addr = socket.getaddrinfo(server, 123, 0, socket.SOCK_DGRAM)[0]
    s = socket.socket(addr[0], socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        req = ntp_request(time.time())
        s.sendto(bytes(req), addr[4])
        data, _ = s.recvfrom(512)
        return ntp_offset(req, data, time.time())
    finally:
        s.close()


def set_clock(target):
    """Set the system clock to `target` (epoch seconds). Tries libc first,
    then the date applets found on Android (toybox / busybox / toolbox).
    Each attempt is verified by reading the clock back."""
    def close_enough():
        return abs(time.time() - target) < 5

    try:
        import ctypes
        libc = ctypes.CDLL(None)

        class timeval(ctypes.Structure):
            _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]
        tv = timeval(int(target), int((target - int(target)) * 1e6))
        if libc.settimeofday(ctypes.byref(tv), None) == 0 and close_enough():
            return "settimeofday"
    except Exception:
        pass
    t = int(round(target))
    stamp = time.strftime("%Y%m%d.%H%M%S", time.gmtime(t))
    for cmd in ("date -u -s @{0}", "date -u @{0}", "TZ=UTC date -s {1}"):
        os.system((cmd + " >/dev/null 2>&1").format(t, stamp))
        if close_enough():
            return cmd.split()[0] + " " + cmd.split()[-1]
    return None


def ntp_loop(server, threshold):
    synced_once = False
    while True:
        try:
            offset, stratum = ntp_query(server)
            if abs(offset) >= threshold:
                how = set_clock(time.time() + offset)
                if how:
                    log("NTP {}: clock stepped by {:+.1f}s ({}, stratum {})".format(
                        server, offset, how, stratum))
                else:
                    log("NTP {}: offset {:+.1f}s but the clock could not be set".format(
                        server, offset))
            elif not synced_once:
                log("NTP {}: offset {:+.3f}s, within {:.0f}s; clock left as is".format(
                    server, offset, threshold))
            synced_once = True
            time.sleep(NTP_INTERVAL)
        except Exception as e:
            log("NTP {}: no valid answer ({}); clock left as is".format(server, e))
            time.sleep(NTP_RETRY)


# ---------------------------------------------------------------------------
# adb watchdog
# ---------------------------------------------------------------------------

def getprop(name):
    try:
        return os.popen("getprop {}".format(name)).read().strip()
    except Exception:
        return ""


def adb_port():
    for prop in ("service.adb.tcp.port", "persist.adb.tcp.port"):
        v = getprop(prop)
        if v.isdigit() and int(v) > 0:
            return int(v)
    return None


def adb_cnxn():
    payload = b"host::\x00"
    hdr = struct.pack("<6I", 0x4E584E43, 0x01000000, 4096, len(payload),
                      sum(bytearray(payload)) & 0xFFFFFFFF, 0x4E584E43 ^ 0xFFFFFFFF)
    return hdr + payload


def adb_alive(port, timeout=10):
    s = None
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout)
        s.settimeout(timeout)
        s.sendall(adb_cnxn())
        got = b""
        while len(got) < 24:
            chunk = s.recv(24 - len(got))
            if not chunk:
                return False
            got += chunk
        return True
    except Exception:
        return False
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def adb_loop():
    failures, last_restart = 0, 0
    while True:
        time.sleep(ADB_INTERVAL)
        try:
            port = adb_port()
            if port is None:
                failures = 0
                continue
            if adb_alive(port):
                failures = 0
                continue
            failures += 1
            log("adbd did not answer on {} ({}/{})".format(port, failures, ADB_FAILURES))
            if failures >= ADB_FAILURES and time.time() - last_restart >= ADB_COOLDOWN:
                os.system("stop adbd; sleep 1; start adbd")
                last_restart = time.time()
                failures = 0
                log("adbd restarted")
        except Exception as e:
            log("adb watchdog error: {}".format(e))


LOCK_NAME = "\0cubej1_cube_guard"


def acquire_instance_lock():
    """Same scheme as mqtt_bridge.py: an abstract unix socket that is freed
    when the process dies. A second copy waits instead of exiting, so init
    does not restart it in a tight loop."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    while True:
        try:
            s.bind(LOCK_NAME)
            return s
        except socket.error:
            log("another cube_guard is running; waiting")
            time.sleep(60)


def main():
    use_jst()
    lock = acquire_instance_lock()  # noqa: F841 (kept open for the lifetime)
    cfg = load_config()
    server = str(cfg.get("ntp_server") or NTP_DEFAULT_SERVER)
    try:
        threshold = max(0.5, float(cfg.get("ntp_step_threshold", NTP_STEP_THRESHOLD)))
    except Exception:
        threshold = NTP_STEP_THRESHOLD
    log("cube_guard start (ntp_server={}, step_threshold={:.0f}s, adb_mode={})".format(
        server, threshold, cfg.get("adb_mode", "persistent")))
    if cfg.get("adb_mode", "persistent") != "off":
        t = threading.Thread(target=adb_loop)
        t.daemon = True
        t.start()
    if not server:
        log("ntp_server is not set in config.json; clock sync is off")
        while True:                   # keep running for the adb watchdog
            time.sleep(3600)
    time.sleep(30)                    # let Wi-Fi come up after boot
    ntp_loop(server, threshold)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("FATAL: " + traceback.format_exc())
        time.sleep(30)
        sys.exit(1)
