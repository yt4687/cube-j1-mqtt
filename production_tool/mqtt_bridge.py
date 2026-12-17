#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
mqtt_bridge.py - Wi-SUN B-route -> ECHONET Lite -> Home Assistant MQTT

Python 2.7 standard library only (runs on the Cube J1). The code also runs on
Python 3 so it can be unit-tested off the device.

Based on tsuyopon123/cube-j1-mqtt (MIT, commit 3bbb6bf). Fixes taken from the
upstream review and from these forks (each credited in README.md):
  nekomami-create/cubeJ1, hals5412, enkunkun, ryuya0124, kotarou2211.

Main differences from upstream:
  - never touches the LED (upstream could leave it dark / hide the stock LED)
  - SKSCAN waits for the real sweep time, keeps only complete results,
    and joins only the meter whose PairID matches the configured B-route ID
  - SKSETPWD / SKSETRBID results are checked; WOPT is written only if needed
  - replies are matched by TID, source object and ESV; notifications skipped
  - EVENT 24 / 29 and repeated timeouts trigger a re-join with back-off
  - "no data" values (e.g. 0x7FFE on the T phase) are not published
  - cumulative energy is not published until the unit (E1) is known
  - MQTT keepalive runs in its own thread, so long scans never drop the
    broker connection; a broker outage no longer stops metering
  - LWT / availability, discovery re-published on every reconnect
  - single instance lock, log rotation, uncaught errors logged
"""

from __future__ import print_function

import binascii
import collections
import json
import os
import re
import select
import socket
import struct
import sys
import threading
import time
import traceback

VERSION = "2026.12.17-fixed1"

# The Cube keeps UTC; logs are written in Japan time (fixed, by the owner's
# choice). A POSIX TZ string needs no tzdata on the device.
TZ_JST = "JST-9"


def use_jst():
    os.environ["TZ"] = TZ_JST
    if hasattr(time, "tzset"):
        time.tzset()


CONFIG_PATH = "/data/local/config.json"
LOG_PATH = "/data/local/mqtt_bridge.log"
LOCK_NAME = "\0cubej1_mqtt_bridge"

DEFAULTS = {
    "mqtt_port": 1883,
    "mqtt_user": "",
    "mqtt_pass": "",
    "mqtt_keepalive": 120,
    "device_id": "cubej1",
    "serial_port": "/dev/ttyS1",
    "poll_interval": 60,
    "erxudp_timeout": 15,
    "rejoin_after_timeouts": 3,
    "log_max_bytes": 1000000,
}

# ---------------------------------------------------------------------------
# Logging (size-limited, one rotated generation)
# ---------------------------------------------------------------------------

_log_lock = threading.Lock()
_log_state = {"path": None, "max": 1000000}


def log(msg):
    line = "[{}] {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    with _log_lock:
        path = _log_state["path"]
        if not path:
            sys.stderr.write(line)
            return
        try:
            if os.path.exists(path) and os.path.getsize(path) > _log_state["max"]:
                os.rename(path, path + ".1")
            with open(path, "a") as f:
                f.write(line)
        except Exception:
            sys.stderr.write(line)


def _excepthook(etype, value, tb):
    log("UNCAUGHT: " + "".join(traceback.format_exception(etype, value, tb)))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DUMMY_BR_IDS = ("00000000000000000000000000000000",)
DUMMY_BR_PWDS = ("0123456789AB",)


def load_config(path=None):
    with open(path or CONFIG_PATH) as f:
        cfg = json.load(f)
    out = dict(DEFAULTS)
    out.update(cfg)
    return out


def check_config(cfg):
    """Return a list of problems. Empty list = usable for Wi-SUN."""
    problems = []
    br_id = str(cfg.get("br_id", ""))
    br_pwd = str(cfg.get("br_pwd", ""))
    if not re.match(r"^[0-9A-Za-z]{32}$", br_id):
        problems.append("br_id must be 32 alphanumeric characters")
    elif br_id in DUMMY_BR_IDS:
        problems.append("br_id is still the sample value")
    if not re.match(r"^[0-9A-Za-z]{12}$", br_pwd):
        problems.append("br_pwd must be 12 alphanumeric characters")
    elif br_pwd in DUMMY_BR_PWDS:
        problems.append("br_pwd is still the sample value")
    return problems


def safe_id(value, default="cubej1"):
    """MQTT topic / HA id: ASCII letters, digits, '_' and '-' only."""
    try:
        v = re.sub(r"[^A-Za-z0-9_-]", "_", u"{}".format(value or ""))[:64]
    except Exception:
        v = ""
    return str(v) or default


def clamp_int(value, default, lo, hi):
    try:
        v = int(value)
    except Exception:
        return default
    return max(lo, min(hi, v))


# ---------------------------------------------------------------------------
# Single instance
# ---------------------------------------------------------------------------

def acquire_instance_lock():
    """Abstract unix socket: released automatically when the process dies.
    A second copy (e.g. init + the installer's direct start) waits instead of
    exiting, so init does not restart it in a tight loop."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    while True:
        try:
            s.bind(LOCK_NAME)
            return s
        except socket.error:
            log("another mqtt_bridge is running; waiting")
            time.sleep(60)


# ---------------------------------------------------------------------------
# Serial port (termios, no pyserial)
# ---------------------------------------------------------------------------

class Serial(object):
    def __init__(self, port, baud=115200):
        import termios
        self.port = port
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
        attrs = termios.tcgetattr(self.fd)
        attrs[0] &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK |
                      termios.ISTRIP | termios.INLCR | termios.IGNCR |
                      termios.ICRNL | termios.IXON)
        attrs[1] &= ~termios.OPOST
        attrs[2] &= ~(termios.CSIZE | termios.PARENB)
        attrs[2] |= termios.CS8 | termios.CREAD | termios.CLOCAL
        attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON |
                      termios.ISIG | termios.IEXTEN)
        attrs[4] = attrs[5] = termios.B115200
        cc = attrs[6]
        if isinstance(cc, list):
            cc = list(cc)
            cc[termios.VMIN] = 1
            cc[termios.VTIME] = 0
            attrs[6] = cc
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        self.buf = bytearray()

    def close(self):
        try:
            os.close(self.fd)
        except Exception:
            pass

    def flush_input(self):
        import termios
        self.buf = bytearray()
        try:
            termios.tcflush(self.fd, termios.TCIFLUSH)
        except Exception:
            pass

    def write(self, data):
        if not isinstance(data, (bytes, bytearray)):
            data = data.encode("ascii")
        data = bytes(bytearray(data))
        while data:
            n = os.write(self.fd, data)
            data = data[n:]

    def readline(self, timeout):
        """One CRLF-terminated line (without CRLF), or None on timeout."""
        deadline = time.time() + timeout
        while True:
            i = self.buf.find(b"\r\n")
            if i >= 0:
                line = bytes(self.buf[:i])
                del self.buf[:i + 2]
                return line.decode("ascii", "replace")
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            r, _, _ = select.select([self.fd], [], [], min(remaining, 1.0))
            if r:
                chunk = os.read(self.fd, 512)
                if chunk:
                    self.buf += bytearray(chunk)


# ---------------------------------------------------------------------------
# SKSTACK-IP helpers (pure functions are unit-tested)
# ---------------------------------------------------------------------------

SCAN_DURATIONS = (4, 5, 6, 7, 8)   # 9+ takes minutes; 11+ is FAIL ER06
SCAN_CHANNELS = 32


def scan_timeout(duration):
    """Seconds to wait for EVENT 22. duration is an exponent, not seconds:
    each channel is scanned for 0.01 * (2**duration + 1) s."""
    return 0.01 * (2 ** duration + 1) * SCAN_CHANNELS + 10


def pair_id_of(br_id):
    """The meter answers only when the beacon carries this (S0A) Pairing ID."""
    return str(br_id).strip().upper()[-8:]


def parse_scan_lines(lines):
    """EPANDESC blocks -> list of dicts. Returns (pans, complete)."""
    pans, cur, complete = [], None, False
    for line in lines:
        s = line.strip()
        if s.startswith("EVENT 20"):
            if cur:
                pans.append(cur)
            cur = {}
        elif s.startswith("EPANDESC"):
            if cur:
                pans.append(cur)
            cur = {}
        elif s.startswith("EVENT 22"):
            if cur:
                pans.append(cur)
            cur = None
            complete = True
            break
        elif cur is not None and ":" in s and not s.startswith("EVENT"):
            k, _, v = s.partition(":")
            cur[k.strip()] = v.strip()
    return [p for p in pans if p], complete


def lqi_of(pan):
    try:
        return int(pan.get("LQI", "0"), 16)
    except Exception:
        return -1


def select_pan(pans, br_id):
    """Best LQI among the PANs that belong to our meter.
    A PAN that reports a different PairID is someone else's meter."""
    want = pair_id_of(br_id)
    ok = []
    for p in pans:
        if not (p.get("Channel") and p.get("Pan ID") and p.get("Addr")):
            continue
        pid = p.get("PairID", p.get("Pairing ID", ""))
        if pid and pid.strip().upper() != want:
            continue
        ok.append(p)
    if not ok:
        return None
    return max(ok, key=lqi_of)


def parse_erxudp(line):
    """ERXUDP line -> (src_ipv6, payload bytearray) or None.
    Tail fields are stable on BP35A1/C0: ... <datalen> <data>."""
    parts = line.split()
    if len(parts) < 9 or parts[0] != "ERXUDP":
        return None
    data_hex = parts[-1]
    try:
        dlen = int(parts[-2], 16)
        data = bytearray(binascii.unhexlify(data_hex))
    except Exception:
        return None
    if len(data) != dlen:
        return None
    return parts[1], data


# ---------------------------------------------------------------------------
# ECHONET Lite
# ---------------------------------------------------------------------------

SEOJ_CONTROLLER = (0x05, 0xFF, 0x01)
EOJ_METER = (0x02, 0x88, 0x01)
EPCS = [0xD3, 0xE1, 0xE7, 0xE0, 0xE3, 0xE8]   # 6 = safe per-request maximum
MAX_EPC_PER_REQUEST = 6


def build_el_get(tid, epcs):
    if len(epcs) > MAX_EPC_PER_REQUEST:
        raise ValueError("too many EPCs in one request")
    f = bytearray(b"\x10\x81")
    f += struct.pack(">H", tid & 0xFFFF)
    f += bytearray(SEOJ_CONTROLLER) + bytearray(EOJ_METER)
    f += bytearray([0x62, len(epcs)])
    for epc in epcs:
        f += bytearray([epc, 0])
    return f


def parse_el(data):
    """-> dict(tid, seoj, esv, props) or None if not a valid EL frame."""
    data = bytearray(data)
    if len(data) < 12 or data[0] != 0x10 or data[1] != 0x81:
        return None
    props, pos = {}, 12
    for _ in range(data[11]):
        if pos + 2 > len(data):
            return None
        epc, pdc = data[pos], data[pos + 1]
        pos += 2
        if pos + pdc > len(data):
            return None
        props[epc] = data[pos:pos + pdc]
        pos += pdc
    return {"tid": (data[2] << 8) | data[3],
            "seoj": tuple(data[4:7]),
            "esv": data[10],
            "props": props}


def is_reply_to(frame, tid):
    return (frame is not None and frame["tid"] == (tid & 0xFFFF)
            and frame["seoj"] == EOJ_METER and frame["esv"] in (0x72, 0x52))


UNIT_MAP = {0x00: 1.0, 0x01: 0.1, 0x02: 0.01, 0x03: 0.001, 0x04: 0.0001,
            0x0A: 10.0, 0x0B: 100.0, 0x0C: 1000.0, 0x0D: 10000.0}


def _u32(b):
    return struct.unpack(">I", bytes(bytearray(b[:4])))[0]


def decode_props(props):
    """Raw properties -> measurements. Values the meter marks as
    'no data' / out of range are left out instead of published."""
    m = {}
    b = props.get(0xD3)
    if b is not None and len(b) >= 4:
        c = _u32(b)
        if c <= 999999:
            m["coefficient"] = c
    b = props.get(0xE1)
    if b is not None and len(b) >= 1 and b[0] in UNIT_MAP:
        m["unit_kwh"] = UNIT_MAP[b[0]]
    b = props.get(0xE7)
    if b is not None and len(b) >= 4:
        v = struct.unpack(">i", bytes(bytearray(b[:4])))[0]
        if -0x7FFFFFFD <= v <= 0x7FFFFFFD:
            m["power_w"] = v
    for epc, key in ((0xE0, "energy_forward_raw"), (0xE3, "energy_reverse_raw")):
        b = props.get(epc)
        if b is not None and len(b) >= 4:
            v = _u32(b)
            if v <= 99999999:
                m[key] = v
    b = props.get(0xE8)
    if b is not None and len(b) >= 4:
        r, t = struct.unpack(">hh", bytes(bytearray(b[:4])))
        # 0x7FFE: no data (T phase of single-phase 2-wire), 0x8000: invalid
        if -0x7FFF <= r <= 0x7FFD:
            m["current_r_a"] = r / 10.0
        if -0x7FFF <= t <= 0x7FFD:
            m["current_t_a"] = t / 10.0
    return m


class EnergyScale(object):
    """Remembers coefficient and unit. Energy is only converted once the
    unit has been read at least once (publishing with a guessed unit makes
    a huge spike in Home Assistant's long-term statistics)."""

    def __init__(self):
        self.coeff = 1
        self.unit = None

    def update(self, m):
        if "coefficient" in m:
            self.coeff = m["coefficient"]
        if "unit_kwh" in m:
            self.unit = m["unit_kwh"]

    def apply(self, m):
        if self.unit is None:
            m.pop("energy_forward_raw", None)
            m.pop("energy_reverse_raw", None)
            return m
        for raw, out in (("energy_forward_raw", "energy_forward_kwh"),
                         ("energy_reverse_raw", "energy_reverse_kwh")):
            if raw in m:
                m[out] = round(m[raw] * self.coeff * self.unit, 4)
        return m


# ---------------------------------------------------------------------------
# Wi-SUN session
# ---------------------------------------------------------------------------

class RejoinNeeded(Exception):
    pass


class ConfigRejected(Exception):
    pass


class WiSun(object):
    def __init__(self, ser, br_id, br_pwd):
        self.ser = ser
        self.br_id = br_id
        self.br_pwd = br_pwd
        self.ipv6 = None
        self.last_pan = None
        self.session_expired = False

    def command(self, cmd, timeout=10):
        """Send one command; return (ok, lines)."""
        self.ser.write(cmd + "\r\n")
        lines = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self.ser.readline(deadline - time.time())
            if line is None:
                break
            lines.append(line)
            if line.startswith("OK"):
                return True, lines
            if line.startswith("FAIL"):
                return False, lines
        return False, lines

    def setup(self):
        os.system("stop wisund >/dev/null 2>&1; stop NDEcLiteAgent >/dev/null 2>&1")
        self.command("SKRESET", timeout=5)
        time.sleep(1)
        self.ser.flush_input()
        ok, lines = self.command("SKSETPWD C {}".format(self.br_pwd))
        if not ok:
            raise ConfigRejected("SKSETPWD failed: {}".format(lines[-1:] or "timeout"))
        ok, lines = self.command("SKSETRBID {}".format(self.br_id))
        if not ok:
            raise ConfigRejected("SKSETRBID failed: {}".format(lines[-1:] or "timeout"))
        self.ensure_ascii_mode()

    def ensure_ascii_mode(self):
        """WOPT writes module flash (about 10,000 writes). Only write it when
        ROPT says it is not already ASCII-hex."""
        ok, lines = self.command("ROPT", timeout=5)
        for line in lines:
            mo = re.match(r"^OK\s+([0-9A-Fa-f]{2})", line)
            if mo and int(mo.group(1), 16) & 0x01:
                return
        log("ROPT={} -> WOPT 1".format(lines[-1:] if lines else "timeout"))
        self.command("WOPT 1")

    def scan(self):
        for duration in SCAN_DURATIONS:
            self.ser.flush_input()
            log("SKSCAN duration={} (wait up to {:.0f}s)".format(
                duration, scan_timeout(duration)))
            self.ser.write("SKSCAN 2 FFFFFFFF {} 0\r\n".format(duration))
            lines = []
            deadline = time.time() + scan_timeout(duration)
            complete = False
            while time.time() < deadline:
                line = self.ser.readline(deadline - time.time())
                if line is None:
                    continue
                lines.append(line)
                if line.startswith("FAIL"):
                    log("SKSCAN {}".format(line))
                    break
                if line.startswith("EVENT 22"):
                    complete = True
                    break
            if not complete:
                log("SKSCAN did not finish; result discarded")
                continue
            pans, _ = parse_scan_lines(lines)
            pan = select_pan(pans, self.br_id)
            if pan:
                return pan
            if pans:
                log("SKSCAN found {} PAN(s) but none with our Pairing ID".format(len(pans)))
            else:
                log("SKSCAN found no PAN")
        return None

    def ll64(self, mac):
        self.ser.write("SKLL64 {}\r\n".format(mac))
        deadline = time.time() + 10
        while time.time() < deadline:
            line = self.ser.readline(deadline - time.time())
            if not line or line.startswith("SKLL64"):
                continue
            mo = re.search(r"([0-9A-Fa-f:]{15,})", line)
            if mo:
                try:
                    socket.inet_pton(socket.AF_INET6, mo.group(1))
                    return mo.group(1)
                except Exception:
                    pass
        return None

    def join(self, use_cached=True):
        """Join the meter. Uses the last PAN first (no scan) when available."""
        self.setup()
        pan = self.last_pan if use_cached else None
        if pan is None:
            pan = self.scan()
            if pan is None:
                raise RuntimeError("no PAN of our meter found")
        log("PAN ch={} panid={} LQI={}".format(
            pan["Channel"], pan["Pan ID"], pan.get("LQI", "?")))
        ipv6 = self.ll64(pan["Addr"])
        if not ipv6:
            raise RuntimeError("SKLL64 failed")
        self.command("SKSREG S2 {}".format(pan["Channel"]))
        self.command("SKSREG S3 {}".format(pan["Pan ID"]))
        self.ser.flush_input()
        self.ser.write("SKJOIN {}\r\n".format(ipv6))
        deadline = time.time() + 90
        while time.time() < deadline:
            line = self.ser.readline(deadline - time.time())
            if line is None:
                continue
            if line.startswith("FAIL"):
                break
            if line.startswith("EVENT 25"):
                self.ipv6 = ipv6
                self.last_pan = pan
                self.session_expired = False
                log("SKJOIN: connected")
                return ipv6
            if line.startswith("EVENT 24"):
                self.last_pan = None
                raise RuntimeError("SKJOIN: PANA authentication failed (EVENT 24)")
        self.last_pan = None
        raise RuntimeError("SKJOIN: no EVENT 25")

    def get(self, tid, epcs, timeout):
        """Send Get and wait for the matching reply. Returns props or None."""
        frame = build_el_get(tid, epcs)
        self.ser.write("SKSENDTO 1 {} 0E1A 1 0 {:04X} ".format(self.ipv6, len(frame)))
        self.ser.write(frame)
        self.ser.write(b"\r\n")
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self.ser.readline(deadline - time.time())
            if line is None:
                continue
            if line.startswith("EVENT 24"):
                raise RejoinNeeded("PANA authentication failed (EVENT 24)")
            if line.startswith("EVENT 29"):
                self.session_expired = True
                log("PANA session expired (EVENT 29)")
                continue
            if not line.startswith("ERXUDP"):
                continue
            rx = parse_erxudp(line)
            if rx is None:
                continue
            frame_in = parse_el(rx[1])
            if is_reply_to(frame_in, tid):
                return frame_in["props"]
            # unsolicited INF (0x73) or a late answer to an earlier TID
        return None


# ---------------------------------------------------------------------------
# Minimal MQTT 3.1.1 client (QoS 0) with a keepalive thread
# ---------------------------------------------------------------------------

def _enc_len(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return out


def _to_bytes(s):
    if isinstance(s, bytearray):
        return bytes(s)
    if isinstance(s, bytes):
        return s
    return s.encode("utf-8")


def _enc_str(s):
    b = bytearray(_to_bytes(s))
    return bytearray(struct.pack(">H", len(b))) + b


def build_connect(client_id, user, password, keepalive, will_topic, will_msg):
    flags = 0x02 | 0x04 | 0x20          # clean session, will, will retain
    if user:
        flags |= 0x80
    if user and password:
        flags |= 0x40
    var = bytearray(b"\x00\x04MQTT\x04") + bytearray([flags]) + \
        bytearray(struct.pack(">H", keepalive))
    pl = _enc_str(client_id) + _enc_str(will_topic) + _enc_str(will_msg)
    if user:
        pl += _enc_str(user)
    if user and password:
        pl += _enc_str(password)
    body = var + pl
    return bytearray([0x10]) + _enc_len(len(body)) + body


def build_publish(topic, payload, retain=False):
    if isinstance(payload, dict):
        payload = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    body = _enc_str(topic) + bytearray(_to_bytes(payload))
    return bytearray([0x30 | (1 if retain else 0)]) + _enc_len(len(body)) + body


class MQTT(object):
    QUEUE_MAX = 100
    QUEUE_MAX_AGE = 300       # do not deliver stale live values

    def __init__(self, host, port, client_id, user, password, keepalive,
                 status_topic, on_connect=None):
        self.host, self.port = host, port
        self.client_id = client_id
        self.user, self.password = user, password
        self.keepalive = keepalive
        self.status_topic = status_topic
        self.on_connect = on_connect
        self.sock = None
        self.lock = threading.RLock()
        self.queue = collections.deque(maxlen=self.QUEUE_MAX)
        self.last_send = 0
        self.ping_sent = None
        self.next_try = 0

    # -- connection ---------------------------------------------------------
    def _connect(self):
        s = socket.create_connection((self.host, self.port), 10)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except Exception:
            pass
        s.sendall(bytes(build_connect(self.client_id, self.user, self.password,
                                      self.keepalive, self.status_topic, "offline")))
        s.settimeout(10)
        ack = bytearray()
        while len(ack) < 4:
            chunk = s.recv(4 - len(ack))
            if not chunk:
                break
            ack += bytearray(chunk)
        if len(ack) < 4 or ack[0] != 0x20:
            s.close()
            raise RuntimeError("bad CONNACK")
        if ack[3] != 0:
            s.close()
            raise RuntimeError("connection refused, code {}".format(ack[3]))
        s.settimeout(None)
        self.sock = s
        self.ping_sent = None
        self.last_send = time.time()
        log("MQTT connected to {}:{}".format(self.host, self.port))
        self._send(build_publish(self.status_topic, "online", retain=True))
        if self.on_connect:
            self.on_connect(self)
        now = time.time()
        while self.queue and self.sock:
            ts, pkt = self.queue.popleft()
            if now - ts <= self.QUEUE_MAX_AGE:
                self._send(pkt)

    def _drop(self, why):
        if self.sock:
            log("MQTT disconnected: {}".format(why))
            try:
                self.sock.close()
            except Exception:
                pass
        self.sock = None

    def _send(self, pkt):
        self.sock.sendall(bytes(pkt))
        self.last_send = time.time()

    def ensure(self):
        """Connect if needed; never blocks for more than ~20 s."""
        with self.lock:
            if self.sock or time.time() < self.next_try:
                return self.sock is not None
            try:
                self._connect()
                return True
            except Exception as e:
                self._drop(e)
                log("MQTT connect failed: {} (retry in 15s)".format(e))
                self.next_try = time.time() + 15
                return False

    def publish(self, topic, payload, retain=False):
        pkt = build_publish(topic, payload, retain)
        with self.lock:
            if self.sock:
                try:
                    self._send(pkt)
                    return True
                except Exception as e:
                    self._drop(e)
            if not retain:
                self.queue.append((time.time(), pkt))
        self.ensure()
        return False

    def publish_now(self, topic, payload, retain=False):
        """Used from on_connect (lock already held, socket fresh)."""
        self._send(build_publish(topic, payload, retain))

    # -- keepalive thread -----------------------------------------------------
    def service(self):
        with self.lock:
            if not self.sock:
                return
            try:
                r, _, _ = select.select([self.sock], [], [], 0)
                if r:
                    data = self.sock.recv(256)
                    if not data:
                        raise RuntimeError("closed by broker")
                    if bytearray(data)[0] == 0xD0:
                        self.ping_sent = None
                now = time.time()
                if self.ping_sent and now - self.ping_sent > self.keepalive:
                    raise RuntimeError("no PINGRESP")
                if not self.ping_sent and now - self.last_send >= self.keepalive / 2.0:
                    self._send(bytearray([0xC0, 0x00]))
                    self.ping_sent = now
            except Exception as e:
                self._drop(e)

    def run_forever(self):
        while True:
            try:
                if not self.ensure():
                    time.sleep(1)
                    continue
                self.service()
            except Exception as e:
                log("MQTT thread error: {}".format(e))
            time.sleep(1)

    def start(self):
        t = threading.Thread(target=self.run_forever)
        t.daemon = True
        t.start()


# ---------------------------------------------------------------------------
# Home Assistant
# ---------------------------------------------------------------------------

SENSOR_DEFS = [
    ("power", "Instantaneous Power", "W", "power", "measurement"),
    ("energy_forward", "Cumulative Energy Fwd", "kWh", "energy", "total_increasing"),
    ("energy_reverse", "Cumulative Energy Rev", "kWh", "energy", "total_increasing"),
    ("current_r", "Current R Phase", "A", "current", "measurement"),
    ("current_t", "Current T Phase", "A", "current", "measurement"),
]


def discovery_messages(device_id):
    base = "cubej/{}".format(device_id)
    device = {"identifiers": [device_id], "name": "Cube J1 Smart Meter",
              "model": "Cube J1", "manufacturer": "NextDrive",
              "sw_version": VERSION}
    out = []
    for sid, name, unit, dclass, sclass in SENSOR_DEFS:
        out.append(("homeassistant/sensor/{}/{}/config".format(device_id, sid), {
            "name": name,
            "unique_id": "{}_{}".format(device_id, sid),
            "state_topic": "{}/{}".format(base, sid),
            "availability_topic": "{}/status".format(base),
            "unit_of_measurement": unit,
            "device_class": dclass,
            "state_class": sclass,
            "device": device,
        }))
    return out


def measurement_messages(device_id, m):
    base = "cubej/{}".format(device_id)
    out = []
    if "power_w" in m:
        out.append(("{}/power".format(base), str(m["power_w"])))
    if "energy_forward_kwh" in m:
        out.append(("{}/energy_forward".format(base), "{:.3f}".format(m["energy_forward_kwh"])))
    if "energy_reverse_kwh" in m:
        out.append(("{}/energy_reverse".format(base), "{:.3f}".format(m["energy_reverse_kwh"])))
    if "current_r_a" in m:
        out.append(("{}/current_r".format(base), "{:.1f}".format(m["current_r_a"])))
    if "current_t_a" in m:
        out.append(("{}/current_t".format(base), "{:.1f}".format(m["current_t_a"])))
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def rejoin_backoff(failures):
    """5 s, 10 s, 20 s ... capped at 300 s."""
    return min(300, 5 * (2 ** max(0, failures - 1)))


def main():
    use_jst()
    sys.excepthook = _excepthook
    cfg = load_config()
    _log_state["path"] = LOG_PATH
    _log_state["max"] = clamp_int(cfg.get("log_max_bytes"), 1000000, 100000, 20000000)
    lock = acquire_instance_lock()  # noqa: F841 (kept open for the lifetime)

    device_id = safe_id(cfg.get("device_id"))
    poll = clamp_int(cfg.get("poll_interval"), 60, 10, 3600)
    rx_timeout = clamp_int(cfg.get("erxudp_timeout"), 15, 5, 60)
    max_misses = clamp_int(cfg.get("rejoin_after_timeouts"), 3, 1, 20)
    keepalive = clamp_int(cfg.get("mqtt_keepalive"), 120, 30, 600)
    log("=== mqtt_bridge {} start device_id={} poll={}s ===".format(VERSION, device_id, poll))

    def on_connect(client):
        for topic, payload in discovery_messages(device_id):
            client.publish_now(topic, payload, retain=True)

    mqtt = MQTT(str(cfg.get("mqtt_host") or "127.0.0.1"), clamp_int(cfg.get("mqtt_port"), 1883, 1, 65535),
                "cubej1_{}".format(device_id), cfg.get("mqtt_user") or "",
                cfg.get("mqtt_pass") or "", keepalive,
                "cubej/{}/status".format(device_id), on_connect)
    mqtt.start()

    problems = check_config(cfg)
    if problems:
        for p in problems:
            log("config: " + p)
        log("B-route settings unusable; Wi-SUN disabled until config.json is fixed")
        while True:
            time.sleep(3600)

    ser = None
    wisun = None
    failures = 0
    scale = EnergyScale()
    tid = 1
    last_measure_log = 0
    while True:
        # -- (re)join --------------------------------------------------------
        try:
            if ser is None or (failures and failures % 5 == 0):
                if ser:
                    ser.close()
                ser = Serial(str(cfg.get("serial_port") or "/dev/ttyS1"))
                if wisun:
                    wisun.ser = ser
            if wisun is None:
                wisun = WiSun(ser, str(cfg["br_id"]), str(cfg["br_pwd"]))
            wisun.join(use_cached=(failures < 2))
            failures = 0
        except ConfigRejected as e:
            log("Wi-SUN: {} - check br_id / br_pwd; retry in 30 min".format(e))
            time.sleep(1800)
            continue
        except Exception as e:
            failures += 1
            wait = rejoin_backoff(failures)
            log("Wi-SUN join failed ({}): {} - retry in {}s".format(failures, e, wait))
            if isinstance(e, OSError) or isinstance(e, IOError):
                if ser:
                    ser.close()
                ser = None
            time.sleep(wait)
            continue

        # -- polling ---------------------------------------------------------
        misses = 0
        next_poll = time.time()
        try:
            while True:
                delay = next_poll - time.time()
                if delay > 0:
                    time.sleep(delay)
                next_poll = max(next_poll + poll, time.time() + 1)
                props = wisun.get(tid, EPCS, rx_timeout)
                tid = (tid + 1) & 0xFFFF
                m = decode_props(props) if props is not None else {}
                if "power_w" not in m:
                    misses += 1
                    log("No usable reply [{}/{}]".format(misses, max_misses))
                    if misses >= max_misses or (wisun.session_expired and misses >= 1):
                        raise RejoinNeeded("no reply x{}".format(misses))
                    continue
                misses = 0
                wisun.session_expired = False
                scale.update(m)
                scale.apply(m)
                for topic, payload in measurement_messages(device_id, m):
                    mqtt.publish(topic, payload)
                if time.time() - last_measure_log >= 600:
                    last_measure_log = time.time()
                    log("Measurements: {}".format(
                        dict((k, v) for k, v in m.items() if not k.endswith("_raw"))))
        except RejoinNeeded as e:
            log("Re-joining Wi-SUN: {}".format(e))
        except Exception as e:
            log("Polling error: {} - re-joining".format(e))
            ser.close()
            ser = None
        time.sleep(5)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        _log_state["path"] = _log_state["path"] or LOG_PATH
        log("FATAL: " + traceback.format_exc())
        time.sleep(30)
        sys.exit(1)
