# -*- coding: utf-8 -*-
"""Tests for web_ui.py: login, rate limit, log viewer, settings form,
validation, saving (with .bak, mode 600), restarts and the POST token."""
import base64
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import unittest

try:
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    from urllib.parse import urlencode
except ImportError:  # pragma: no cover
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "production_tool"))
import web_ui as w  # noqa: E402

BASE_CFG = {
    "br_id": "0123456789ABCDEF0123456789ABCDEF", "br_pwd": "XYZ123456789",
    "mqtt_host": "192.168.1.10", "mqtt_port": 1883, "mqtt_user": "", "mqtt_pass": "",
    "device_id": "cubej1", "serial_port": "/dev/ttyS1", "poll_interval": 60,
    "ntp_server": "192.168.1.1", "adb_mode": "persistent",
    "webui_user": "admin", "webui_password": "secret-pass-1",
}


class WebUITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        w.LOCAL = cls.dir
        w.CONFIG_PATH = os.path.join(cls.dir, "config.json")
        w.LOG_PATH = os.path.join(cls.dir, "web_ui.log")
        cls.restarts = []
        w.restart_service = lambda name: cls.restarts.append(name) or u"再起動しました"
        w.apply_adb = lambda mode: cls.restarts.append("adb:" + mode) or u"adb changed"
        w.State.restart_self = lambda: cls.restarts.append("self")
        cls.httpd = w.Server(("127.0.0.1", 0), w.Handler)
        cls.port = cls.httpd.server_address[1]
        t = threading.Thread(target=cls.httpd.serve_forever)
        t.daemon = True
        t.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        with open(w.CONFIG_PATH, "w") as f:
            json.dump(BASE_CFG, f)
        os.chmod(w.CONFIG_PATH, 0o600)
        for p in ("config.json.bak",):
            if os.path.exists(os.path.join(self.dir, p)):
                os.remove(os.path.join(self.dir, p))
        del self.restarts[:]
        w.State.failures.clear()

    # -- helpers --------------------------------------------------------
    def req(self, path, data=None, user="admin", pw="secret-pass-1"):
        r = Request("http://127.0.0.1:{}{}".format(self.port, path),
                    data=urlencode(data).encode() if data is not None else None)
        if user is not None:
            r.add_header("Authorization", "Basic " + base64.b64encode(
                "{}:{}".format(user, pw).encode()).decode())
        try:
            resp = urlopen(r, timeout=10)
            return resp.status, resp.read().decode("utf-8"), resp.headers
        except HTTPError as e:
            return e.code, e.read().decode("utf-8"), e.headers

    def form(self, **changes):
        cfg = dict(w.DEFAULTS)
        cfg.update(BASE_CFG)
        cfg.update(changes)
        data = dict((k, str(v)) for k, v in cfg.items() if k in [f[0] for f in w.FIELDS])
        data["token"] = w.State.token
        return data

    def saved(self):
        with open(w.CONFIG_PATH) as f:
            return json.load(f)

    # -- auth -------------------------------------------------------------
    def test_login_required(self):
        code, body, headers = self.req("/logs", user=None)
        self.assertEqual(code, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])
        self.assertEqual(self.req("/logs", pw="wrong")[0], 401)
        self.assertEqual(self.req("/logs")[0], 200)

    def test_rate_limit(self):
        for _ in range(w.MAX_FAILS):
            self.assertEqual(self.req("/logs", pw="bad")[0], 401)
        self.assertEqual(self.req("/logs")[0], 429)       # even the right password waits
        w.State.failures.clear()
        self.assertEqual(self.req("/logs")[0], 200)

    def test_no_password_configured_means_no_login(self):
        cfg = dict(BASE_CFG, webui_password="")
        with open(w.CONFIG_PATH, "w") as f:
            json.dump(cfg, f)
        self.assertEqual(self.req("/logs", pw="")[0], 401)

    def test_pairing_ap_client_refused(self):
        orig = w.PAIRING_AP_PREFIX
        w.PAIRING_AP_PREFIX = "127.0.0."
        try:
            self.assertEqual(self.req("/logs")[0], 403)
        finally:
            w.PAIRING_AP_PREFIX = orig

    # -- logs -------------------------------------------------------------
    def test_log_tail_and_escape(self):
        with open(os.path.join(self.dir, "mqtt_bridge.log"), "w") as f:
            for i in range(1000):
                f.write("[t] line {}\n".format(i))
            f.write("<script>alert(1)</script>\n")
        code, body, _ = self.req("/logs?file=bridge&lines=100")
        self.assertEqual(code, 200)
        self.assertIn("line 999", body)
        self.assertNotIn("line 900\n", body)      # 100 lines = 901..999 + the script line
        self.assertIn("line 901", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("<script>alert", body)
        code, body, _ = self.req("/logs?file=bridge&lines=all")
        self.assertIn("line 0\n", body)

    def test_log_other_files_old_and_missing(self):
        os.makedirs(os.path.join(self.dir, "cubej1-fixed"), exist_ok=True)
        with open(os.path.join(self.dir, "cubej1-fixed", "install.log"), "w") as f:
            f.write("install ok\n")
        with open(os.path.join(self.dir, "cube_guard.log.1"), "w") as f:
            f.write("older guard\n")
        self.assertIn("install ok", self.req("/logs?file=install")[1])
        self.assertIn("older guard", self.req("/logs?file=guard&old=1")[1])
        self.assertIn("ファイルがありません", self.req("/logs?file=guard")[1])
        code, body, _ = self.req("/logs?file=../../etc/passwd")
        self.assertEqual(code, 200)                        # falls back to the bridge log
        self.assertNotIn("root:", body)

    def test_download(self):
        with open(os.path.join(self.dir, "mqtt_bridge.log"), "w") as f:
            f.write("abc\n")
        code, body, headers = self.req("/download?file=bridge")
        self.assertEqual((code, body), (200, "abc\n"))
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertEqual(self.req("/download?file=nope")[0], 404)

    def test_auto_refresh(self):
        self.assertIn('http-equiv="refresh"', self.req("/logs?refresh=10")[1])

    # -- settings ----------------------------------------------------------
    def test_settings_show_all_values_including_secrets(self):
        code, body, _ = self.req("/settings")
        self.assertEqual(code, 200)
        for v in ("XYZ123456789", "0123456789ABCDEF0123456789ABCDEF", "secret-pass-1", "192.168.1.10"):
            self.assertIn(v, body)
        self.assertIn(w.State.token, body)

    def test_post_without_token_refused(self):
        data = self.form(poll_interval=30)
        data["token"] = "x" * 32
        self.assertEqual(self.req("/settings", data)[0], 403)
        self.assertEqual(self.saved()["poll_interval"], 60)

    def test_invalid_input_not_saved(self):
        code, body, _ = self.req("/settings", self.form(br_id="short", poll_interval=5,
                                                        mqtt_host="a b", webui_password="x"))
        self.assertEqual(code, 200)
        self.assertIn("保存していません", body)
        self.assertEqual(len(re.findall("class='err'", body)), 4)
        self.assertEqual(self.saved(), BASE_CFG)
        self.assertEqual(self.restarts, [])

    def test_save_bridge_setting(self):
        code, body, _ = self.req("/settings", self.form(poll_interval=30, mqtt_pass="p'w\"<d>"))
        self.assertIn("保存しました", body)
        cfg = self.saved()
        self.assertEqual(cfg["poll_interval"], 30)
        self.assertEqual(cfg["mqtt_pass"], "p'w\"<d>")
        self.assertIn("value='p&#39;w&quot;&lt;d&gt;'", body)
        self.assertEqual(self.restarts, ["mqtt_ha_bridge"])
        self.assertEqual(stat.S_IMODE(os.stat(w.CONFIG_PATH).st_mode), 0o600)
        bak = os.path.join(self.dir, "config.json.bak")
        self.assertEqual(stat.S_IMODE(os.stat(bak).st_mode), 0o600)
        with open(bak) as f:
            self.assertEqual(json.load(f)["poll_interval"], 60)

    def test_non_ascii_value(self):
        self.req("/settings", self.form(mqtt_pass="ぱす"))
        self.assertEqual(self.saved()["mqtt_pass"], u"ぱす")

    def test_save_ntp_and_adb(self):
        self.req("/settings", self.form(ntp_server="192.168.1.2", adb_mode="boot"))
        self.assertEqual(self.restarts, ["cubej_guard", "adb:boot"])

    def test_save_webui_password_restarts_web_ui(self):
        self.req("/settings", self.form(webui_password="new-secret-2"))
        time.sleep(1.5)
        self.assertIn("self", self.restarts)
        self.assertEqual(self.req("/logs", pw="new-secret-2")[0], 200)

    def test_unchanged(self):
        code, body, _ = self.req("/settings", self.form())
        self.assertIn("変更はありません", body)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "config.json.bak")))

    def test_empty_ntp_server_allowed(self):
        code, body, _ = self.req("/settings", self.form(ntp_server=""))
        self.assertIn("保存しました", body)
        self.assertEqual(self.saved()["ntp_server"], "")

    def test_port_conflicts_refused(self):
        code, body, _ = self.req("/settings", self.form(webui_port=5555))
        self.assertIn("重なるポート", body)

    def test_sample_br_saved_with_warning(self):
        code, body, _ = self.req("/settings", self.form(br_id="0" * 32))
        self.assertIn("保存しました", body)
        self.assertIn("見本の値のまま", body)
        self.assertEqual(self.saved()["br_id"], "0" * 32)

    def test_rate_limit_counts_from_last_failure(self):
        now = time.time()
        w.State.failures["127.0.0.1"] = (w.MAX_FAILS, now - w.BLOCK_SECONDS + 60)
        self.assertEqual(self.req("/logs")[0], 429)       # last failure 4 min ago
        w.State.failures["127.0.0.1"] = (w.MAX_FAILS, now - w.BLOCK_SECONDS - 1)
        self.assertEqual(self.req("/logs")[0], 200)

    def test_adb_help_mentions_disconnect(self):
        self.assertIn("つながっている adb は切れます", self.req("/settings")[1])


class ProcessTest(unittest.TestCase):
    """main() as a real process: waits without a password, then serves;
    a web UI setting change re-executes the process in place."""

    def test_main_lifecycle(self):
        import socket
        import subprocess
        d = tempfile.mkdtemp()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        cfg = dict(BASE_CFG, webui_port=port)
        with open(os.path.join(d, "config.json"), "w") as f:
            json.dump(cfg, f)
        pt = os.path.join(os.path.dirname(HERE), "production_tool")
        script = os.path.join(d, "boot.py")
        with open(script, "w") as f:
            f.write("import sys\nsys.path.insert(0, {pt!r})\nimport web_ui as w\n"
                    "w.LOCAL = {d!r}\nw.CONFIG_PATH = {d!r} + '/config.json'\n"
                    "w.LOG_PATH = {d!r} + '/web_ui.log'\n"
                    "w.LOCK_NAME = '\\0cubej1_webui_test_{port}'\n"
                    "w.restart_service = lambda n: 'ok'\nw.apply_adb = lambda m: 'ok'\n"
                    "w.main()\n".format(pt=pt, d=d, port=port))
        proc = subprocess.Popen([sys.executable, script])
        try:
            url = "http://127.0.0.1:{}".format(port)

            def get(pw):
                r = Request(url + "/settings")
                r.add_header("Authorization", "Basic " + base64.b64encode(
                    ("admin:" + pw).encode()).decode())
                try:
                    resp = urlopen(r, timeout=5)
                    return resp.status, resp.read().decode()
                except HTTPError as e:
                    return e.code, ""
                except Exception:
                    return None, ""
            for _ in range(50):
                st, body = get("secret-pass-1")
                if st == 200:
                    break
                time.sleep(0.2)
            self.assertEqual(st, 200)
            token = re.search(r"name='token' value='([0-9a-f]+)'", body).group(1)
            form = dict((k, str(v)) for k, v in dict(w.DEFAULTS, **cfg).items()
                        if k in [f[0] for f in w.FIELDS])
            form.update(webui_password="second-pass", token=token)
            r = Request(url + "/settings", data=urlencode(form).encode())
            r.add_header("Authorization", "Basic " + base64.b64encode(b"admin:secret-pass-1").decode())
            urlopen(r, timeout=5).read()
            for _ in range(50):
                time.sleep(0.2)
                if get("second-pass")[0] == 200:
                    break
            self.assertEqual(get("second-pass")[0], 200)
            self.assertEqual(get("secret-pass-1")[0], 401)
            self.assertIsNone(proc.poll())            # same process, re-executed
        finally:
            proc.kill()


class FirewallTest(unittest.TestCase):
    def test_valid_port(self):
        self.assertEqual([w.valid_port(v) for v in (9090, "9090", 1000, 5555, "x", None)],
                         [9090, 9090, 8080, 8080, 8080, 8080])

    def test_ensure_firewall_adds_missing_rules_only(self):
        listings = {
            "iptables": "    0     0 REJECT     tcp  --  p2p+   *   0.0.0.0/0  0.0.0.0/0  tcp dpt:9090 reject-with icmp-port-unreachable\n",
            "ip6tables": "",
        }
        ran = []
        orig_popen, orig_run = w.os.popen, w.run

        class R(object):
            def __init__(self, text):
                self.text = text

            def read(self):
                return self.text
        w.os.popen = lambda cmd: R(listings[cmd.split()[0]])
        w.run = lambda cmd: ran.append(cmd) or 0
        try:
            w.ensure_firewall(9090)
        finally:
            w.os.popen, w.run = orig_popen, orig_run
        self.assertEqual(ran, ["ip6tables -I INPUT -i p2p+ -p tcp --dport 9090 -j REJECT"])


class ValidateTest(unittest.TestCase):
    def test_changed_targets(self):
        old = dict(w.DEFAULTS, **BASE_CFG)
        self.assertEqual(w.changed_targets(old, dict(old, mqtt_host="x")), ["mqtt_ha_bridge"])
        self.assertEqual(w.changed_targets(old, dict(old, adb_mode="off")), ["cubej_guard", "adb"])
        self.assertEqual(w.changed_targets(old, dict(old, webui_port=8081)), ["webui"])

    def test_tail_small_file(self):
        fd, p = tempfile.mkstemp()
        os.write(fd, b"a\nb\nc\n")
        os.close(fd)
        self.assertEqual(w.tail(p, 2).strip().split("\n"), ["b", "c"])
        self.assertIsNone(w.tail(p + "x", 2))


if __name__ == "__main__":
    unittest.main()
