# -*- coding: utf-8 -*-
"""End-to-end test: mqtt_bridge.main() talks to a simulated BP35C0 Wi-SUN
module over a pseudo-terminal and to a fake MQTT broker.

Scenario: join -> 2 good polls (first preceded by an unsolicited INF) ->
the meter goes silent -> the bridge re-joins on its own -> polls again.
"""
import binascii
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "production_tool"))
sys.path.insert(0, HERE)

import mqtt_bridge as mb          # noqa: E402
from test_bridge import FakeBroker, el_reply, erxudp   # noqa: E402

BR_ID = "0123456789ABCDEF0123456789ABCDEF"
METER_LL = "FE80:0000:0000:0000:021C:6400:030C:12A4"


class FakeModule(threading.Thread):
    daemon = True

    def __init__(self, fd):
        threading.Thread.__init__(self)
        self.fd = fd
        self.buf = b""
        self.log = []
        self.silent = False
        self.polls = 0

    def send(self, *lines):
        os.write(self.fd, "".join(l + "\r\n" for l in lines).encode())

    def run(self):
        while True:
            try:
                self.buf += os.read(self.fd, 4096)
            except OSError:
                return
            while True:
                if self.buf.startswith(b"SKSENDTO"):
                    head_end = self.buf.find(b" ", 0)
                    parts = self.buf.split(b" ", 7)
                    if len(parts) < 8:
                        break
                    n = int(parts[6], 16)
                    head = b" ".join(parts[:7]) + b" "
                    if len(self.buf) < len(head) + n + 2:
                        break
                    frame = self.buf[len(head):len(head) + n]
                    self.buf = self.buf[len(head) + n + 2:]
                    self.on_get(bytearray(frame))
                    continue
                i = self.buf.find(b"\r\n")
                if i < 0:
                    break
                line = self.buf[:i].decode()
                self.buf = self.buf[i + 2:]
                self.on_line(line)

    def on_line(self, line):
        self.log.append(line)
        cmd = line.split(" ")[0]
        self.send(line)                               # echo, like SKSTACK
        if cmd == "ROPT":
            self.send("OK 01")
        elif cmd == "SKSCAN":
            self.send("OK", "EVENT 20 FE80:0000:0000:0000:021D:1290:0003:C890 0", "EPANDESC",
                      "  Channel:21", "  Channel Page:09", "  Pan ID:8888",
                      "  Addr:001C64000304A1B2", "  LQI:E1", "  Side:0",
                      "  PairID:" + BR_ID[-8:],
                      "EVENT 22 FE80:0000:0000:0000:021D:1290:0003:C890 0")
        elif cmd == "SKLL64":
            self.send(METER_LL)
        elif cmd == "SKJOIN":
            self.silent = False
            self.send("OK", "EVENT 21 " + METER_LL + " 0 02", "EVENT 25 " + METER_LL + " 0")
        else:
            self.send("OK")

    def on_get(self, frame):
        self.log.append("GET")
        self.send("EVENT 21 {} 0 00".format(METER_LL), "OK")
        if self.silent:
            return
        tid = (frame[2] << 8) | frame[3]
        self.polls += 1
        if self.polls == 1:
            inf = el_reply(tid, [(0xD5, [1, 2, 0x88, 1])], esv=0x73, seoj=(0x0E, 0xF0, 0x01))
            self.send(erxudp(inf))
        reply = el_reply(tid, [(0xD3, [0, 0, 0, 1]), (0xE1, [1]), (0xE7, [0, 0, 1, 0x2C]),
                               (0xE0, [0, 0, 0x30, 0x39]), (0xE3, [0, 0, 0, 0]),
                               (0xE8, [0, 0x1E, 0x7F, 0xFE])])
        self.send(erxudp(reply))
        if self.polls == 2:
            self.silent = True                        # PANA session dies


class TestEndToEnd(unittest.TestCase):
    def test_join_poll_publish_rejoin(self):
        master, slave = os.openpty()
        module = FakeModule(master)
        module.start()
        broker = FakeBroker()
        tmp = tempfile.mkdtemp()
        cfg = {"br_id": BR_ID, "br_pwd": "XYZ123456789", "mqtt_host": "127.0.0.1",
               "mqtt_port": broker.port, "device_id": "t1", "serial_port": os.ttyname(slave),
               "poll_interval": 1, "erxudp_timeout": 1, "rejoin_after_timeouts": 2}
        with open(os.path.join(tmp, "config.json"), "w") as f:
            json.dump(cfg, f)
        mb.CONFIG_PATH = os.path.join(tmp, "config.json")
        mb.LOG_PATH = os.path.join(tmp, "bridge.log")
        mb.LOCK_NAME = "\0cubej1_test_{}".format(os.getpid())
        orig_clamp = mb.clamp_int
        mb.clamp_int = lambda v, d, lo, hi: orig_clamp(v, d, 1, hi)
        mb.os.system = lambda c: 0
        t = threading.Thread(target=mb.main)
        t.daemon = True
        t.start()
        deadline = time.time() + 60
        while time.time() < deadline:
            if module.log.count("SKJOIN " + METER_LL) >= 2 and module.polls >= 3:
                break
            time.sleep(0.5)
        time.sleep(1)
        log = open(mb.LOG_PATH).read()
        pubs = broker.publishes()
        self.assertGreaterEqual(module.log.count("SKJOIN " + METER_LL), 2, log)
        self.assertEqual(sum(1 for l in module.log if l.startswith("SKSCAN")), 1, log)  # rejoin used cached PAN
        self.assertNotIn("WOPT 1", module.log)                 # ROPT said already set
        self.assertIn(("cubej/t1/status", "online", True), pubs)
        self.assertIn(("cubej/t1/power", "300", False), pubs)
        self.assertIn(("cubej/t1/energy_forward", "1234.500", False), pubs)
        self.assertIn(("cubej/t1/current_r", "3.0", False), pubs)
        self.assertNotIn("cubej/t1/current_t", [p[0] for p in pubs])   # 0x7FFE
        self.assertIn("Re-joining Wi-SUN", log)
        self.assertIn("PAN ch=21 panid=8888", log)


if __name__ == "__main__":
    unittest.main()
