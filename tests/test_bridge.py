# -*- coding: utf-8 -*-
"""Unit tests for mqtt_bridge.py, cube_guard.py and install_helper.py.

Run:  python3 -m unittest discover -s tests -v
(The device runs Python 2.7; the code is written for both.)
"""
import binascii
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PT = os.path.join(os.path.dirname(HERE), "production_tool")
sys.path.insert(0, PT)

import mqtt_bridge as mb   # noqa: E402
import cube_guard as cg    # noqa: E402

mb._log_state["path"] = os.path.join(tempfile.mkdtemp(), "bridge.log")


def el_reply(tid, props, esv=0x72, seoj=(0x02, 0x88, 0x01)):
    f = bytearray(b"\x10\x81") + bytearray(struct.pack(">H", tid))
    f += bytearray(seoj) + bytearray([0x05, 0xFF, 0x01, esv, len(props)])
    for epc, data in props:
        f += bytearray([epc, len(data)]) + bytearray(data)
    return f


def erxudp(frame, src="FE80:0000:0000:0000:021C:6400:030C:12A4", port="0E1A"):
    h = binascii.hexlify(bytes(frame)).decode().upper()
    return "ERXUDP {} FE80:0000:0000:0000:021D:1290:0003:C890 {} 0E1A 001C64000302A4D2 E7 1 0 {:04X} {}".format(
        src, port, len(frame), h)


class FakeSerial(object):
    def __init__(self, lines):
        self.lines = list(lines)
        self.written = []

    def write(self, data):
        self.written.append(data)

    def readline(self, timeout):
        if self.lines:
            return self.lines.pop(0)
        time.sleep(min(timeout, 0.01))
        return None

    def flush_input(self):
        pass


class TestScan(unittest.TestCase):
    def test_scan_timeout_follows_sweep_time(self):
        # duration is an exponent: 8 -> 0.01*(256+1)*32 + 10 = 92.24 s
        self.assertAlmostEqual(mb.scan_timeout(8), 92.24, places=2)
        self.assertGreater(mb.scan_timeout(4), 10)
        self.assertEqual(max(mb.SCAN_DURATIONS), 8)

    def test_parse_and_select_pairid(self):
        br_id = "0123456789ABCDEF0123456789ABCDEF"
        lines = ["OK", "EVENT 20 FE80:0000:0000:0000:1111:2222:3333:4444 0",
                 "EPANDESC", "  Channel:21", "  Channel Page:09", "  Pan ID:8888",
                 "  Addr:001C640000000001", "  LQI:F0", "  Side:0", "  PairID:11111111",
                 "EVENT 20 FE80:0000:0000:0000:1111:2222:3333:5555 0",
                 "EPANDESC", "  Channel:33", "  Pan ID:1234",
                 "  Addr:001C640000000002", "  LQI:40", "  PairID:89ABCDEF",
                 "EVENT 22 FE80:0000:0000:0000:021D:1290:0003:C890 0"]
        pans, complete = mb.parse_scan_lines(lines)
        self.assertTrue(complete)
        self.assertEqual(len(pans), 2)
        best = mb.select_pan(pans, br_id)
        # the stronger PAN belongs to another house (PairID mismatch)
        self.assertEqual(best["Pan ID"], "1234")

    def test_select_pan_without_pairid_field(self):
        pans = [{"Channel": "21", "Pan ID": "1", "Addr": "A", "LQI": "10"},
                {"Channel": "22", "Pan ID": "2", "Addr": "B", "LQI": "90"}]
        self.assertEqual(mb.select_pan(pans, "X" * 32)["Pan ID"], "2")

    def test_incomplete_scan(self):
        pans, complete = mb.parse_scan_lines(["EPANDESC", "  Channel:21"])
        self.assertFalse(complete)


class TestEchonet(unittest.TestCase):
    def test_build_get(self):
        f = mb.build_el_get(0x1234, mb.EPCS)
        self.assertEqual(binascii.hexlify(bytes(f)).decode().upper(),
                         "1081123405FF010288016206D300E100E700E000E300E800")
        with self.assertRaises(ValueError):
            mb.build_el_get(1, list(range(7)))

    def test_parse_erxudp_checks_length(self):
        f = el_reply(1, [(0xE7, [0, 0, 1, 0])])
        src, data = mb.parse_erxudp(erxudp(f))
        self.assertEqual(bytes(data), bytes(f))
        bad = erxudp(f).rsplit(" ", 2)
        self.assertIsNone(mb.parse_erxudp(bad[0] + " 0001 " + bad[2]))

    def test_reply_matching(self):
        f = mb.parse_el(el_reply(7, [(0xE7, [0, 0, 1, 0])]))
        self.assertTrue(mb.is_reply_to(f, 7))
        self.assertFalse(mb.is_reply_to(f, 8))
        inf = mb.parse_el(el_reply(7, [(0xD5, [1, 2, 0x88, 1])], esv=0x73,
                                   seoj=(0x0E, 0xF0, 0x01)))
        self.assertFalse(mb.is_reply_to(inf, 7))

    def test_decode_valid(self):
        props = mb.parse_el(el_reply(1, [
            (0xD3, [0, 0, 0, 1]), (0xE1, [0x01]), (0xE7, [0, 0, 0x01, 0xF4]),
            (0xE0, [0, 0x01, 0x86, 0xA0]), (0xE3, [0, 0, 0, 5]),
            (0xE8, [0, 0x1E, 0, 0x14])]))["props"]
        m = mb.decode_props(props)
        self.assertEqual(m["power_w"], 500)
        self.assertEqual(m["current_r_a"], 3.0)
        self.assertEqual(m["current_t_a"], 2.0)
        s = mb.EnergyScale()
        s.update(m)
        s.apply(m)
        self.assertAlmostEqual(m["energy_forward_kwh"], 10000.0)

    def test_decode_no_data_values(self):
        props = {0xE8: bytearray([0, 0x1E, 0x7F, 0xFE]),
                 0xE7: bytearray([0x7F, 0xFF, 0xFF, 0xFE]),
                 0xE0: bytearray([0xFF, 0xFF, 0xFF, 0xFE])}
        m = mb.decode_props(props)
        self.assertEqual(m["current_r_a"], 3.0)
        self.assertNotIn("current_t_a", m)       # 0x7FFE = single-phase 2-wire
        self.assertNotIn("power_w", m)
        self.assertNotIn("energy_forward_raw", m)

    def test_get_sna_partial(self):
        props = mb.parse_el(el_reply(1, [(0xD3, []), (0xE7, [0, 0, 0, 9])], esv=0x52))
        self.assertTrue(mb.is_reply_to(props, 1))
        m = mb.decode_props(props["props"])
        self.assertEqual(m, {"power_w": 9})

    def test_energy_waits_for_unit(self):
        s = mb.EnergyScale()
        m = s.apply({"energy_forward_raw": 123, "power_w": 1})
        self.assertNotIn("energy_forward_kwh", m)
        s.update({"unit_kwh": 0.1})
        m = s.apply({"energy_forward_raw": 123})
        self.assertAlmostEqual(m["energy_forward_kwh"], 12.3)

    def test_wisun_get_skips_notifications_and_stale_tid(self):
        stale = el_reply(4, [(0xE7, [0, 0, 0, 1])])
        inf = el_reply(5, [(0xD5, [1])], esv=0x73, seoj=(0x0E, 0xF0, 0x01))
        good = el_reply(5, [(0xE7, [0, 0, 0, 42])])
        ser = FakeSerial(["EVENT 21 FE80 0 00", "OK", erxudp(stale), erxudp(inf),
                          "EVENT 29 FE80", erxudp(good)])
        w = mb.WiSun(ser, "A" * 32, "B" * 12)
        w.ipv6 = "FE80:0000:0000:0000:021C:6400:030C:12A4"
        props = w.get(5, mb.EPCS, 2)
        self.assertEqual(mb.decode_props(props)["power_w"], 42)
        self.assertTrue(w.session_expired)

    def test_wisun_get_event24(self):
        w = mb.WiSun(FakeSerial(["EVENT 24 FE80"]), "A" * 32, "B" * 12)
        w.ipv6 = "FE80::1"
        with self.assertRaises(mb.RejoinNeeded):
            w.get(1, mb.EPCS, 1)

    def test_wisun_get_timeout(self):
        w = mb.WiSun(FakeSerial([]), "A" * 32, "B" * 12)
        w.ipv6 = "FE80::1"
        self.assertIsNone(w.get(1, mb.EPCS, 0.2))

    def test_setup_checks_ok_fail(self):
        ser = FakeSerial(["SKRESET", "OK", "SKSETPWD C x", "FAIL ER06"])
        w = mb.WiSun(ser, "A" * 32, "B" * 12)
        orig = os.system
        os.system = lambda c: 0
        try:
            with self.assertRaises(mb.ConfigRejected):
                w.setup()
        finally:
            os.system = orig

    def test_wopt_only_when_needed(self):
        ser = FakeSerial(["ROPT", "OK 01"])
        mb.WiSun(ser, "A" * 32, "B" * 12).ensure_ascii_mode()
        self.assertEqual(ser.written, ["ROPT\r\n"])
        ser = FakeSerial(["ROPT", "OK 00", "WOPT 1", "OK"])
        mb.WiSun(ser, "A" * 32, "B" * 12).ensure_ascii_mode()
        self.assertEqual(ser.written, ["ROPT\r\n", "WOPT 1\r\n"])


class TestTimeZone(unittest.TestCase):
    def test_programs_log_in_jst(self):
        import web_ui as w
        old = os.environ.get("TZ")
        try:
            for mod in (mb, cg, w):
                os.environ["TZ"] = "UTC0"
                time.tzset()
                mod.use_jst()
                self.assertEqual(time.strftime("%Y-%m-%d %H:%M", time.localtime(0)), "1970-01-01 09:00")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


class TestConfig(unittest.TestCase):
    def test_check_config(self):
        self.assertTrue(mb.check_config({"br_id": "0" * 32, "br_pwd": "0123456789AB"}))
        self.assertEqual(mb.check_config({"br_id": "A1" * 16, "br_pwd": "XYZ123456789"}), [])
        self.assertTrue(mb.check_config({"br_id": "short", "br_pwd": "x"}))

    def test_safe_id_and_clamp(self):
        self.assertEqual(mb.safe_id("cube j1/åb"), "cube_j1__b")
        self.assertEqual(mb.safe_id(""), "cubej1")
        self.assertEqual(mb.clamp_int("5", 60, 10, 3600), 10)
        self.assertEqual(mb.clamp_int("x", 60, 10, 3600), 60)

    def test_backoff(self):
        self.assertEqual([mb.rejoin_backoff(i) for i in (1, 2, 3, 7, 20)], [5, 10, 20, 300, 300])


class FakeBroker(object):
    """Accepts one client at a time, records packets, answers CONNECT/PING."""

    def __init__(self, answer_ping=True):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]
        self.packets = []
        self.answer_ping = answer_ping
        self.conns = []
        t = threading.Thread(target=self.run)
        t.daemon = True
        t.start()

    def read_packet(self, c):
        h = c.recv(1)
        if not h:
            return None
        mult, length = 1, 0
        while True:
            b = bytearray(c.recv(1))[0]
            length += (b & 127) * mult
            mult *= 128
            if not b & 128:
                break
        body = b""
        while len(body) < length:
            body += c.recv(length - len(body))
        return bytearray(h)[0], body

    def run(self):
        while True:
            c, _ = self.srv.accept()
            self.conns.append(c)
            threading.Thread(target=self.client, args=(c,)).start()

    def client(self, c):
        try:
            while True:
                p = self.read_packet(c)
                if p is None:
                    return
                self.packets.append(p)
                if p[0] == 0x10:
                    c.sendall(b"\x20\x02\x00\x00")
                elif p[0] == 0xC0 and self.answer_ping:
                    c.sendall(b"\xD0\x00")
        except Exception:
            return

    def publishes(self):
        out = []
        for t, body in self.packets:
            if t & 0xF0 == 0x30:
                n = struct.unpack(">H", body[:2])[0]
                out.append((body[2:2 + n].decode(), body[2 + n:].decode(), bool(t & 1)))
        return out


class TestMQTT(unittest.TestCase):
    def test_connect_packet_has_will_and_auth(self):
        p = mb.build_connect("cid", "u", "p", 120, "cubej/x/status", "offline")
        self.assertEqual(p[0], 0x10)
        self.assertEqual(p[2 + 7], 0x02 | 0x04 | 0x20 | 0x80 | 0x40)
        self.assertIn(b"cubej/x/status", bytes(p))
        p = mb.build_connect("cid", "", "", 120, "t", "offline")
        self.assertEqual(p[2 + 7], 0x02 | 0x04 | 0x20)

    def test_remaining_length(self):
        self.assertEqual(bytes(mb._enc_len(321)), b"\xC1\x02")
        self.assertEqual(len(mb.build_publish("t", "x" * 200)), 1 + 2 + 2 + 1 + 200)

    def test_online_discovery_publish_and_ping(self):
        br = FakeBroker()

        def on_connect(c):
            for t, pl in mb.discovery_messages("dev"):
                c.publish_now(t, pl, retain=True)
        m = mb.MQTT("127.0.0.1", br.port, "cid", "", "", 30, "cubej/dev/status", on_connect)
        self.assertTrue(m.ensure())
        m.publish("cubej/dev/power", "123")
        m.last_send -= 20                      # keepalive/2 passed -> ping
        m.service()
        time.sleep(0.3)
        m.service()
        pubs = br.publishes()
        self.assertEqual(pubs[0], ("cubej/dev/status", "online", True))
        disc = [p for p in pubs if p[0].startswith("homeassistant/")]
        self.assertEqual(len(disc), 5)
        self.assertEqual(json.loads(disc[0][1])["availability_topic"], "cubej/dev/status")
        self.assertIn(("cubej/dev/power", "123", False), pubs)
        self.assertTrue(any(t == 0xC0 for t, _ in br.packets))
        self.assertIsNone(m.ping_sent)        # PINGRESP seen
        self.assertIsNotNone(m.sock)

    def test_no_pingresp_drops_connection(self):
        br = FakeBroker(answer_ping=False)
        m = mb.MQTT("127.0.0.1", br.port, "cid", "", "", 30, "s", None)
        m.ensure()
        m.last_send -= 20
        m.service()
        m.ping_sent -= 31
        m.service()
        self.assertIsNone(m.sock)

    def test_broker_down_queues_and_does_not_block(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                              # nothing listens here
        m = mb.MQTT("127.0.0.1", port, "cid", "", "", 30, "s", None)
        t0 = time.time()
        self.assertFalse(m.publish("a", "1"))
        self.assertFalse(m.publish("a", "2"))  # second try is rate limited
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(len(m.queue), 2)
        m.queue.appendleft((time.time() - 1000, mb.build_publish("old", "x")))
        br = FakeBroker()
        m.port = br.port
        m.next_try = 0
        m.ensure()
        time.sleep(0.3)
        topics = [p[0] for p in br.publishes()]
        self.assertIn("a", topics)
        self.assertNotIn("old", topics)        # stale values are dropped


class FakeNTP(object):
    def __init__(self, offset=100.0, stratum=2, echo=True, mode=4):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.bind(("127.0.0.1", 0))
        self.port = self.s.getsockname()[1]
        self.offset, self.stratum, self.echo, self.mode = offset, stratum, echo, mode
        t = threading.Thread(target=self.run)
        t.daemon = True
        t.start()

    def run(self):
        while True:
            data, addr = self.s.recvfrom(512)
            now = time.time() + self.offset
            ts = struct.pack(">II", int(now) + cg.NTP_EPOCH_DELTA, 0)
            r = bytearray(48)
            r[0] = (0 << 6) | (4 << 3) | self.mode
            r[1] = self.stratum
            r[24:32] = bytearray(data[40:48]) if self.echo else bytearray(8)
            r[32:40] = bytearray(ts)
            r[40:48] = bytearray(ts)
            self.s.sendto(bytes(r), addr)


class TestNTP(unittest.TestCase):
    def query(self, srv):
        orig = socket.getaddrinfo
        socket.getaddrinfo = lambda h, p, *a: orig(h, srv.port, *a)
        try:
            return cg.ntp_query("127.0.0.1", timeout=2)
        finally:
            socket.getaddrinfo = orig

    def test_offset(self):
        off, stratum = self.query(FakeNTP(offset=100.0))
        self.assertAlmostEqual(off, 100.0, delta=1.0)
        self.assertEqual(stratum, 2)

    def test_rejects_bad_replies(self):
        for kw in ({"stratum": 0}, {"echo": False}, {"mode": 3}):
            with self.assertRaises(ValueError):
                self.query(FakeNTP(**kw))

    def test_guard_single_instance(self):
        cg.LOCK_NAME = "\0cubej1_guard_test_{}".format(os.getpid())
        first = cg.acquire_instance_lock()
        orig_sleep = cg.time.sleep
        calls = []

        def fake_sleep(sec):
            calls.append(sec)
            first.close()                      # first copy exits
        cg.time.sleep = fake_sleep
        try:
            second = cg.acquire_instance_lock()
        finally:
            cg.time.sleep = orig_sleep
        self.assertEqual(calls, [60])          # waited instead of exiting
        second.close()

    def test_default_server(self):
        self.assertEqual(cg.NTP_DEFAULT_SERVER, "")          # no house-specific default
        cfg = json.load(open(os.path.join(PT, "config.json")))
        self.assertEqual(cfg["ntp_server"], "")

    def test_adb_probe(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def answer():
            c, _ = srv.accept()
            c.recv(64)
            c.sendall(b"A" * 24)
            c.close()
        threading.Thread(target=answer).start()
        self.assertTrue(cg.adb_alive(port, timeout=2))
        srv.close()
        self.assertFalse(cg.adb_alive(port, timeout=1))


class TestHelper(unittest.TestCase):
    def run_helper(self, *args):
        p = subprocess.run([sys.executable, os.path.join(PT, "install_helper.py")] + list(args),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        return p.returncode, dict(l.split("=", 1) for l in p.stdout.split())

    def tmp(self, text):
        fd, path = tempfile.mkstemp()
        os.write(fd, text.encode())
        os.close(fd)
        return path

    def test_check_config(self):
        rc, kv = self.run_helper("check-config", os.path.join(PT, "config.json"))
        self.assertEqual((rc, kv["CFG_VALID"], kv["BR_VALID"], kv["NTP_SERVER"], kv["ADB_MODE"]),
                         (0, "1", "0", "none", "persistent"))
        path = self.tmp(json.dumps({"mqtt_host": "x; rm -rf /", "br_id": "A" * 32}))
        rc, kv = self.run_helper("check-config", path)
        self.assertEqual(kv["CFG_VALID"], "0")
        self.assertEqual(kv["MQTT_HOST"], "invalid")
        rc, kv = self.run_helper("check-config", self.tmp("{broken"))
        self.assertEqual((rc, kv["CFG_VALID"]), (2, "0"))

    def test_check_wifi(self):
        rc, kv = self.run_helper("check-wifi", os.path.join(PT, "wpa_supplicant.conf"))
        self.assertEqual(kv["WIFI_VALID"], "0")
        good = 'ctrl_interface=/data/misc/wifi/sockets\nnetwork={\n ssid="home"\n psk="secret123"\n key_mgmt=WPA-PSK\n}\n'
        rc, kv = self.run_helper("check-wifi", self.tmp(good))
        self.assertEqual(kv["WIFI_VALID"], "1")
        rc, kv = self.run_helper("check-wifi", self.tmp(good.replace("secret123", "short")))
        self.assertEqual(kv["WIFI_VALID"], "0")

    def test_disable_rc_handles_triggers(self):
        src = self.tmp("service fms /usr/sbin/fms\n    class late_start\n    group root\n\n"
                       "on property:sys.net=1\n    restart fms\n    start other\n")
        dst = src + ".out"
        rc, kv = self.run_helper("disable-rc", src, dst)
        text = open(dst).read()
        self.assertEqual(rc, 0)
        self.assertIn("    disabled", text)
        self.assertIn("#cubej1-fixed#     restart fms", text)
        self.assertIn("\n    start other", text)
        # disabling twice changes nothing; restock gives the original back
        rc, _ = self.run_helper("disable-rc", dst, dst + "2")
        self.assertEqual(open(dst + "2").read(), text)
        self.run_helper("restock-rc", dst, dst + "3")
        self.assertEqual(open(dst + "3").read().strip(), open(src).read().strip())

    def test_firewall_patch_and_restock(self):
        sh = self.tmp("#!/system/bin/sh\nrun() {\n    iptables --flush INPUT\n"
                      "    for p in $POLICY; do\n        iptables -I INPUT -i $IF -p tcp --dport $PORT -j REJECT\n"
                      "    done\n}\n")
        rc, kv = self.run_helper("patch-fw-sh", sh, sh + ".p")
        self.assertEqual((rc, kv["PATCHED"]), (0, "2"))
        patched = open(sh + ".p").read()
        self.assertIn("    ip6tables --flush INPUT", patched)
        rc, kv = self.run_helper("patch-fw-sh", sh + ".p", sh + ".pp")
        self.assertEqual(open(sh + ".pp").read(), patched)
        self.run_helper("restock-fw-sh", sh + ".p", sh + ".r")
        self.assertEqual(open(sh + ".r").read(), open(sh).read())
        conf = self.tmp('# conf\nPOLICY="p2p+:5555,p2p+:80"\n')
        rc, kv = self.run_helper("restock-policy", conf, conf + ".r")
        self.assertIn('POLICY=""', open(conf + ".r").read())
        rc, kv = self.run_helper("set-policy", conf + ".r", conf + ".s", "p2p+:5555")
        self.assertIn('POLICY="p2p+:5555"', open(conf + ".s").read())
        rc, kv = self.run_helper("set-policy", conf, conf + ".x", "a;b")
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
