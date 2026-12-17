# -*- coding: utf-8 -*-
"""Runs production_tool against a simulated Cube J1 file system, once per
starting state, under several /bin/sh implementations (mksh is what the
Cube's /system/bin/sh is closest to; busybox ash and dash catch bashisms).

Android pieces are replaced by small stubs: setprop/getprop (files),
start/stop (init knows only the rc files that existed at "boot"),
mount (records rw/ro), wpa_cli, iptables/ip6tables, chown, sleep (no-op).
A fake MQTT broker and a fake NTP server run on 127.0.0.1.

Run:  python3 -m unittest tests.test_installer -v
"""
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_PT = os.path.join(os.path.dirname(HERE), "production_tool")
SHELLS = [s for s in (["mksh"], ["busybox", "sh"], ["dash"]) if shutil.which(s[0])]
EPOCH = 2208988800

STOCK_FW_SH = """#!/system/bin/sh
# stock-like iptables_firewall.sh (layout as on the Cube)
. "${CUBEJ_TEST_ROOT}/system/etc/iptables_firewall.conf"
run() {
    iptables --flush INPUT
    for p in $(echo "$POLICY" | tr ',' ' '); do
        IF=${p%%:*}; PORT=${p##*:}
        iptables -I INPUT -i $IF -p tcp --dport $PORT -j REJECT
    done
}
[ "$1" = "-run" ] && run
"""
STOCK_FW_CONF = '# Configuration file for iptables_firewall.sh\nPOLICY=""\n'


def stock_rc(svc, exe):
    return ("service {} {}\n    class late_start\n    group root system readproc\n"
            "    seclabel u:r:shell:s0\n").format(svc, exe)


STOCK_RC = {
    "wisund": stock_rc("wisund", "/usr/sbin/wisund /dev/ttyS1 1"),
    "ndeclite_agent": stock_rc("NDEcLiteAgent", "/usr/sbin/ndeclite_agent"),
    "gndctrl": "service gndctrl /usr/sbin/gndctrl\n    class late_start\n    user root\n    group root\n",
    "tlsdated": ("on post-fs-data\n    mkdir /data/misc/tlsdated 0755 root system\n\n"
                 "service tlsdated /usr/sbin/tlsdated -v -- /usr/sbin/tlsdate -H newsignaling.nextdrive.io\n"
                 "    class late_start\n    user root\n    group system\n"),
    "sessiond": stock_rc("sessiond", "/usr/sbin/sessiond") + "\non property:net.up=1\n    restart sessiond\n",
    "fms": stock_rc("fms", "/usr/sbin/fms"),
    "fmssecman": stock_rc("fmssecman", "/usr/sbin/fmssecman"),
    "NDCloudDaemon": stock_rc("NDCloudDaemon", "/usr/sbin/NDCloudDaemon"),
    "rds": stock_rc("rds", "/usr/sbin/rdsfmsclient"),
    "iijschedule": stock_rc("iijschedule", "/usr/sbin/iijschedule"),
    "transman": stock_rc("transman", "/usr/sbin/transman"),
}

STUBS = {
    "setprop": 'mkdir -p "$CUBEJ_TEST_ROOT/props"; printf %s "$2" > "$CUBEJ_TEST_ROOT/props/$1"\n',
    "getprop": 'cat "$CUBEJ_TEST_ROOT/props/$1" 2>/dev/null; echo\n',
    "mount": 'echo "$2" >> "$CUBEJ_TEST_ROOT/mount.log"\n',
    "chown": 'exit 0\n',
    "sleep": 'case "$1" in 1[0-9]|[2-9][0-9]) exec /bin/sleep 1;; esac\n',
    "wpa_cli": 'echo "$@" >> "$CUBEJ_TEST_ROOT/wpa.log"; echo OK\n',
    "iptables": ('f="$CUBEJ_TEST_ROOT/fw4"; case "$1" in --flush) : > "$f";; -I) shift; echo "-A $*" >> "$f";;'
                 ' -S|-L) cat "$f" 2>/dev/null;; esac\n'),
    "ip6tables": ('f="$CUBEJ_TEST_ROOT/fw6"; case "$1" in --flush) : > "$f";; -I) shift; echo "-A $*" >> "$f";;'
                  ' -S|-L) cat "$f" 2>/dev/null;; esac\n'),
    # init: only services whose rc existed at boot are known
    "start": ('R="$CUBEJ_TEST_ROOT"; echo "start $1" >> "$R/svc.log"\n'
              'grep -qx "$1" "$R/boot_services" || exit 1\n'
              'rc=$(grep -l "^service $1 " "$R/system/etc/init/"*.rc 2>/dev/null | head -1)\n'
              'script=$(sed -n "s/^service $1 [^ ]* \\([^ ]*\\).*/\\1/p" "$rc")\n'
              'case "$script" in */data/local/*.py) "$CUBEJ_PY" "$R$script" >/dev/null 2>&1 & echo $! > "$R/run_$1";; esac\n'
              'printf running > "$R/props/init.svc.$1"\n'),
    "stop": ('R="$CUBEJ_TEST_ROOT"; echo "stop $1" >> "$R/svc.log"\n'
             '[ -f "$R/run_$1" ] && kill $(cat "$R/run_$1") 2>/dev/null; rm -f "$R/run_$1"\n'
             '[ -f "$R/props/init.svc.$1" ] && printf stopped > "$R/props/init.svc.$1"; exit 0\n'),
    # python: the helper runs for real; services just sleep with the script
    # path on their command line so the installer can find them in /proc
    "fakepy": ('case "$1" in *install_helper.py) exec "%s" "$@";; esac\n'
               'exec "%s" -c "import time; time.sleep(60)" "$@"\n') % (sys.executable, sys.executable),
}


class FakeBroker(threading.Thread):
    daemon = True

    def __init__(self):
        threading.Thread.__init__(self)
        self.s = socket.socket()
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(50)
        self.port = self.s.getsockname()[1]
        self.start()

    def run(self):
        while True:
            c, _ = self.s.accept()
            c.close()


class FakeNTP(threading.Thread):
    daemon = True

    def __init__(self):
        threading.Thread.__init__(self)
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.bind(("127.0.0.1", 0))
        self.port = self.s.getsockname()[1]
        self.start()

    def run(self):
        while True:
            data, addr = self.s.recvfrom(512)
            ts = struct.pack(">II", int(time.time()) + EPOCH, 0)
            r = bytearray(48)
            r[0], r[1] = 0x24, 2
            r[24:32] = bytearray(data[40:48])
            r[32:40] = r[40:48] = bytearray(ts)
            self.s.sendto(bytes(r), addr)


BROKER = FakeBroker()
NTP = FakeNTP()


class Cube(object):
    """A simulated Cube root file system plus a USB stick."""

    def __init__(self, shell):
        self.shell = shell
        self.root = tempfile.mkdtemp(prefix="cube_")
        self.usb = os.path.join(self.root, "usb")
        self.pt = os.path.join(self.usb, "production_tool")
        self.bin = os.path.join(self.root, "bin")
        for d in ("system/etc/init", "usr/sbin", "data/local", "data/misc/wifi", "props", "usb", "bin"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        for name, body in STUBS.items():
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(p, 0o755)
        shutil.copytree(SRC_PT, self.pt)
        open(os.path.join(self.usb, "CubeJMTS.txt"), "w").close()
        self.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789")
        self.set_wifi("home-ap", "secret-pass")
        self.write("system/etc/iptables_firewall.conf", STOCK_FW_CONF)
        self.write("usr/sbin/iptables_firewall.sh", STOCK_FW_SH, 0o755)
        for n, text in STOCK_RC.items():
            self.write("system/etc/init/{}.rc".format(n), text)
        self.write("data/misc/wifi/wpa_supplicant.conf",
                   'ctrl_interface=/data/misc/wifi/sockets\nnetwork={\n ssid="old"\n psk="oldpass12"\n}\n')

    # -- helpers ----------------------------------------------------------------
    def path(self, rel):
        return os.path.join(self.root, rel)

    def write(self, rel, text, mode=0o644):
        p = self.path(rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, mode)

    def read(self, rel):
        with open(self.path(rel)) as f:
            return f.read()

    def exists(self, rel):
        return os.path.exists(self.path(rel))

    def set_config(self, **kw):
        cfg = json.load(open(os.path.join(SRC_PT, "config.json")))
        cfg.update({"mqtt_host": "127.0.0.1", "mqtt_port": BROKER.port, "ntp_server": "127.0.0.1",
                    "webui_password": "test-pass-123"})
        cfg.update(kw)
        with open(os.path.join(self.pt, "config.json"), "w") as f:
            json.dump(cfg, f)

    def set_wifi(self, ssid, psk):
        with open(os.path.join(self.pt, "wpa_supplicant.conf"), "w") as f:
            f.write('ctrl_interface=/data/misc/wifi/sockets\nupdate_config=1\n\nnetwork={\n'
                    '        ssid="%s"\n        psk="%s"\n        key_mgmt=WPA-PSK\n}\n' % (ssid, psk))

    def boot(self):
        """Reboot: kill services, init learns the rc files that exist now."""
        self.kill_all()
        names = []
        init = self.path("system/etc/init")
        for f in os.listdir(init):
            for line in open(os.path.join(init, f)):
                if line.startswith("service "):
                    names.append(line.split()[1])
        with open(self.path("boot_services"), "w") as f:
            f.write("\n".join(names) + "\n")
        for f in os.listdir(self.path("props")):
            if f.startswith("init.svc."):
                os.remove(os.path.join(self.path("props"), f))

    def run(self):
        if not self.exists("boot_services"):
            self.boot()
        env = dict(os.environ)
        env.update({"PATH": self.bin + ":" + env["PATH"], "CUBEJ_TEST_ROOT": self.root,
                    "CUBEJ_PT": self.pt, "CUBEJ_PY": os.path.join(self.bin, "fakepy"),
                    "CUBEJ_USB": self.usb, "CUBEJ_NO_LED": "1"})
        # NTP probe goes to 127.0.0.1:<fake port>
        env["PYTHONPATH"] = self.bin
        with open(os.path.join(self.bin, "sitecustomize.py"), "w") as f:
            f.write("import socket\n_o = socket.getaddrinfo\n"
                    "def g(h, p, *a, **k):\n    return _o(h, %d if p == 123 else p, *a, **k)\n"
                    "socket.getaddrinfo = g\n" % NTP.port)
        p = subprocess.run(self.shell + [os.path.join(self.pt, "production_tool")], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=120)
        self.output = p.stdout
        self.rc = p.returncode
        self.result = open(os.path.join(self.usb, "cubej1_result.txt")).read() \
            if os.path.exists(os.path.join(self.usb, "cubej1_result.txt")) else ""
        return self.rc

    def procs(self, script):
        out = []
        for d in os.listdir("/proc"):
            if d.isdigit():
                try:
                    c = open("/proc/%s/cmdline" % d, "rb").read().replace(b"\0", b" ").decode()
                except Exception:
                    continue
                if self.path("data/local/" + script) in c:
                    out.append(int(d))
        return out

    def kill_all(self):
        for s in ("mqtt_bridge.py", "cube_guard.py", "web_ui.py"):
            for pid in self.procs(s):
                try:
                    os.kill(pid, 9)
                except Exception:
                    pass

    def mode(self, rel):
        return stat.S_IMODE(os.stat(self.path(rel)).st_mode)

    def cleanup(self):
        self.kill_all()
        shutil.rmtree(self.root, ignore_errors=True)


class InstallerStates(object):
    """Mixin; subclasses set SHELL."""
    SHELL = None

    def setUp(self):
        self.c = Cube(self.SHELL)

    def tearDown(self):
        self.c.cleanup()

    def assertInstalled(self, c, expect_result="installed"):
        self.assertEqual(c.rc, 0, c.result)
        first = c.result.splitlines()[1]
        self.assertIn(expect_result, first, c.result)
        for rel in ("data/local/mqtt_bridge.py", "data/local/cube_guard.py", "data/local/web_ui.py",
                    "data/local/config.json", "system/etc/init/mqtt_ha_bridge.rc",
                    "system/etc/init/cubej_guard.rc", "system/etc/init/cubej_webui.rc"):
            self.assertTrue(c.exists(rel), rel)
        self.assertEqual(c.mode("data/local/config.json"), 0o600)
        for n in ("wisund", "ndeclite_agent", "tlsdated", "sessiond", "fms", "transman"):
            self.assertIn("    disabled", c.read("system/etc/init/%s.rc" % n), n)
            self.assertEqual(c.mode("system/etc/init/%s.rc" % n), 0o644)
        self.assertNotIn("disabled", c.read("system/etc/init/gndctrl.rc"))
        self.assertIn("#cubej1-fixed#     restart sessiond", c.read("system/etc/init/sessiond.rc"))
        self.assertIn("p2p+:5555", c.read("system/etc/iptables_firewall.conf"))
        self.assertIn("ip6tables --flush INPUT", c.read("usr/sbin/iptables_firewall.sh"))
        self.assertEqual(c.read("usr/sbin/iptables_firewall.sh").count("ip6tables"), 2)
        self.assertGreater(len(c.read("fw6").splitlines()), 5)
        self.assertEqual(open(c.path("mount.log")).read().split()[-1], "ro,remount")
        self.assertEqual(len(c.procs("mqtt_bridge.py")), 1)
        self.assertEqual(len(c.procs("cube_guard.py")), 1)
        self.assertEqual(len(c.procs("web_ui.py")), 1)
        for n, text in STOCK_RC.items():   # backups equal the true stock files
            self.assertEqual(c.read("data/local/cubej1-fixed/stock/%s.rc" % n).strip(), text.strip(), n)
        self.assertEqual(c.read("data/local/cubej1-fixed/stock/iptables_firewall.conf"), STOCK_FW_CONF)
        self.assertEqual(c.read("data/local/cubej1-fixed/stock/iptables_firewall.sh").strip(),
                         STOCK_FW_SH.strip())

    # -- states -------------------------------------------------------------
    def test_01_stock_cube_first_install(self):
        c = self.c
        c.run()
        self.assertInstalled(c, "installed")
        self.assertNotIn("warning", c.result.splitlines()[1])
        self.assertIn('ssid="home-ap"', c.read("data/misc/wifi/wpa_supplicant.conf"))
        self.assertIn("started mqtt_ha_bridge directly", c.result)
        self.assertEqual(c.read("props/persist.adb.tcp.port"), "5555")
        self.assertIn("NTP 127.0.0.1 answers", c.result)
        # Japan time: the Cube setting and the timestamps of this run
        self.assertEqual(c.read("props/persist.sys.timezone"), "Asia/Tokyo")
        stamp = c.result.splitlines()[1][:16]
        jst = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 9 * 3600))
        self.assertLess(abs(time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M"))
                            - time.mktime(time.strptime(jst, "%Y-%m-%d %H:%M"))), 180)

    def test_02_rerun_same_stick_changes_nothing(self):
        c = self.c
        c.run()
        c.boot()                       # USB left in: next boot runs it again
        c.run()
        self.assertInstalled(c, "installed")
        self.assertNotIn("written:", c.result)
        self.assertNotIn("warning", c.result.splitlines()[1])
        c.run()                        # and once more within the same boot
        self.assertIn("mqtt_ha_bridge already running and unchanged", c.result)
        # Wi-Fi settings from the stick are applied on every run from USB
        self.assertEqual(c.read("wpa.log").count("reconfigure"), 3)
        self.assertIn("Wi-Fi settings from the stick applied", c.result)
        self.assertEqual(len(c.procs("mqtt_bridge.py")), 1)

    def test_03_config_change_restarts_services(self):
        c = self.c
        c.run()
        c.boot()
        c.run()
        old = c.procs("mqtt_bridge.py")
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789", poll_interval=30)
        c.run()
        self.assertInstalled(c)
        self.assertIn("started mqtt_ha_bridge", c.result)
        self.assertNotEqual(old, c.procs("mqtt_bridge.py"))

    def test_04_upstream_version_installed(self):
        c = self.c
        up = os.path.join(os.path.dirname(os.path.dirname(SRC_PT)), "repo/cube-j1-mqtt/production_tool")
        c.write("system/etc/init/wisund.rc", STOCK_RC["wisund"].replace("    group", "    disabled\n    group"))
        c.write("system/etc/init/ndeclite_agent.rc",
                STOCK_RC["ndeclite_agent"].replace("    group", "    disabled\n    group"))
        c.write("system/etc/init/mqtt_ha_bridge.rc", open(os.path.join(SRC_PT, "mqtt_ha_bridge.rc")).read(), 0o666)
        c.write("data/local/mqtt_bridge.py", "# upstream bridge\n")
        c.boot()
        c.run()
        self.assertInstalled(c)
        self.assertIn("other-bridge", c.result)

    def test_05_hals5412_fork_installed(self):
        c = self.c
        bk = "data/local/cubej1-backup/20260616-120000/"
        for n in ("wisund", "tlsdated", "sessiond"):
            c.write(bk + n + ".rc", STOCK_RC[n])
            c.write("system/etc/init/%s.rc" % n, stock_rc(n, "/x") + "    disabled\n")
        c.write("system/etc/init/tlsdated.rc", STOCK_RC["tlsdated"].replace(
            "newsignaling.nextdrive.io", "www.google.com"))
        c.write("system/etc/init/disable_p2p_ap.rc", "service disable_p2p_ap /system/bin/sh /x\n    oneshot\n")
        c.write("system/etc/init/cubej1_wifi_recovery.rc", "service cubej1_wifirec /system/bin/sh /y\n")
        c.boot()
        c.run()
        self.assertInstalled(c, "installed with")
        self.assertTrue(c.exists("data/local/cubej1-fixed/foreign/disable_p2p_ap.rc"))
        self.assertFalse(c.exists("system/etc/init/cubej1_wifi_recovery.rc"))
        self.assertIn("hals5412", c.result)

    def test_06_nekomami_cubej1_installed(self):
        c = self.c
        c.write("data/local/stock_wisund.rc", STOCK_RC["wisund"])
        c.write("system/etc/init/wisund.rc", "service wisund /usr/sbin/wisund\n    disabled\n")
        c.write("system/etc/iptables_firewall.conf", 'POLICY="p2p+:5555,p2p+:8080"\n')
        c.write("data/local/stock_iptables_firewall.conf", STOCK_FW_CONF)
        sh = STOCK_FW_SH.replace("    iptables --flush INPUT", "    iptables --flush INPUT\n    ip6tables --flush INPUT")
        c.write("usr/sbin/iptables_firewall.sh", sh, 0o755)
        c.write("system/etc/init/meter_hub.rc", "service meter_hub /usr/bin/python /data/local/meter_hub.py\n")
        c.boot()
        c.run()
        self.assertInstalled(c)
        self.assertIn("left as is (no conflict): meter_hub", c.result)
        self.assertTrue(c.exists("system/etc/init/meter_hub.rc"))

    def test_07_gndctrl_disabled_is_repaired(self):
        c = self.c
        c.write("system/etc/init/gndctrl.rc", STOCK_RC["gndctrl"] + "    disabled\n")
        c.boot()
        c.run()
        self.assertInstalled(c, "installed with 1 warning")
        self.assertIn("gndctrl had been disabled", c.result)

    def test_08_gndctrl_rc_missing(self):
        c = self.c
        os.remove(c.path("system/etc/init/gndctrl.rc"))
        c.run()
        self.assertEqual(c.rc, 0)
        self.assertIn("service gndctrl", c.read("system/etc/init/gndctrl.rc"))

    def test_09_sample_values_on_stick_keep_installed_config(self):
        c = self.c
        c.run()
        c.set_config()                              # sample br_id / br_pwd
        with open(os.path.join(SRC_PT, "wpa_supplicant.conf")) as f:
            open(os.path.join(c.pt, "wpa_supplicant.conf"), "w").write(f.read())
        c.boot()
        c.run()
        self.assertInstalled(c, "installed with 2 warning")
        self.assertIn("XYZ123456789", c.read("data/local/config.json"))
        self.assertIn('ssid="home-ap"', c.read("data/misc/wifi/wpa_supplicant.conf"))

    def test_10_factory_reset_stock_with_samples(self):
        c = self.c
        c.set_config()
        with open(os.path.join(SRC_PT, "wpa_supplicant.conf")) as f:
            open(os.path.join(c.pt, "wpa_supplicant.conf"), "w").write(f.read())
        c.run()
        self.assertInstalled(c, "installed with")
        self.assertIn("sample values", c.result)
        self.assertIn('ssid="old"', c.read("data/misc/wifi/wpa_supplicant.conf"))

    def test_11_broken_config_fails_without_touching_system(self):
        c = self.c
        open(os.path.join(c.pt, "config.json"), "w").write("{broken")
        c.run()
        self.assertEqual(c.rc, 1)
        self.assertIn("FAILED", c.result)
        self.assertNotIn("disabled", c.read("system/etc/init/wisund.rc"))
        self.assertFalse(c.exists("mount.log"))

    def test_12_half_finished_earlier_run(self):
        c = self.c
        c.run()
        # simulate a run cut off while writing: temp file left, rc missing,
        # bridge file truncated, / left read-write
        c.write("system/etc/init/wisund.rc.cubej1tmp", "junk")
        os.remove(c.path("system/etc/init/mqtt_ha_bridge.rc"))
        c.write("data/local/mqtt_bridge.py", "# trunc")
        c.boot()
        c.run()
        self.assertInstalled(c)
        self.assertFalse(c.exists("system/etc/init/wisund.rc.cubej1tmp"))

    def test_13_uninstall_restores_stock(self):
        c = self.c
        c.write("props/persist.sys.usb.config", "mtp")
        c.run()
        self.assertEqual(c.read("props/persist.sys.usb.config"), "mtp,adb")
        c.boot()
        open(os.path.join(c.pt, "UNINSTALL"), "w").close()
        c.run()
        self.assertEqual(c.rc, 0)
        self.assertIn("uninstalled", c.result)
        for n, text in STOCK_RC.items():
            self.assertEqual(c.read("system/etc/init/%s.rc" % n).strip(), text.strip(), n)
        self.assertEqual(c.read("system/etc/iptables_firewall.conf"), STOCK_FW_CONF)
        self.assertFalse(c.exists("system/etc/init/mqtt_ha_bridge.rc"))
        self.assertFalse(c.exists("data/local/config.json"))
        self.assertEqual(c.procs("mqtt_bridge.py"), [])
        self.assertEqual(c.read("props/persist.adb.tcp.port"), "-1")
        self.assertEqual(c.read("props/persist.sys.usb.config"), "mtp")
        self.assertEqual(c.read("props/persist.sys.timezone"), "GMT")   # was not set before
        self.assertFalse(c.exists("data/local/led_effect.sh"))
        self.assertFalse(c.exists("data/local/web_ui.py"))
        self.assertFalse(c.exists("system/etc/init/cubej_webui.rc"))
        self.assertEqual(c.procs("web_ui.py"), [])
        # and installing again afterwards works
        os.remove(os.path.join(c.pt, "UNINSTALL"))
        c.boot()
        c.run()
        self.assertInstalled(c)

    def test_14_adb_mode_off_and_boot(self):
        c = self.c
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789", adb_mode="off")
        c.run()
        self.assertEqual(c.read("props/service.adb.tcp.port"), "-1")
        self.assertEqual(c.read("props/persist.adb.tcp.port"), "-1")
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789", adb_mode="boot")
        c.run()
        self.assertEqual(c.read("props/service.adb.tcp.port"), "5555")
        self.assertEqual(c.read("props/persist.adb.tcp.port"), "-1")

    def test_15_world_writable_rc_fixed(self):
        c = self.c
        c.write("system/etc/init/meter_hub.rc", "service meter_hub /x\n", 0o666)
        c.run()
        self.assertEqual(c.mode("system/etc/init/meter_hub.rc"), 0o644)

    def test_16_broker_and_ntp_unreachable_are_warnings(self):
        c = self.c
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789",
                     mqtt_port=1, ntp_server="192.0.2.1")
        c.run()
        self.assertInstalled(c, "installed with 2 warning")
        self.assertIn("not reachable", c.result)
        self.assertIn("did not answer", c.result)

    def test_17_upstream_sample_mqtt_host_warns(self):
        c = self.c
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789",
                     mqtt_host="192.168.1.254")
        c.run()
        self.assertIn("upstream sample value 192.168.1.254", c.result)
        self.assertIn("installed with", c.result.splitlines()[1])

    def test_18_absent_stock_rc_removed_on_uninstall(self):
        c = self.c
        os.remove(c.path("system/etc/init/wisund.rc"))
        c.run()
        self.assertIn("disabled", c.read("system/etc/init/wisund.rc"))   # fallback rc
        open(os.path.join(c.pt, "UNINSTALL"), "w").close()
        c.run()
        self.assertFalse(c.exists("system/etc/init/wisund.rc"))

    def test_19_web_edited_config_survives_reboot_with_stick(self):
        c = self.c
        c.run()
        cfg = json.loads(c.read("data/local/config.json"))
        cfg["poll_interval"] = 30                    # as if saved in the web UI
        c.write("data/local/config.json", json.dumps(cfg), 0o600)
        c.boot()
        c.run()
        self.assertInstalled(c)
        self.assertEqual(json.loads(c.read("data/local/config.json"))["poll_interval"], 30)
        self.assertIn("unchanged since it was last installed", c.result)

    def test_20_changed_stick_config_wins_and_keeps_bak(self):
        c = self.c
        c.run()
        cfg = json.loads(c.read("data/local/config.json"))
        cfg["poll_interval"] = 30
        c.write("data/local/config.json", json.dumps(cfg), 0o600)
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789", poll_interval=90)
        c.run()
        self.assertInstalled(c)
        self.assertEqual(json.loads(c.read("data/local/config.json"))["poll_interval"], 90)
        self.assertEqual(json.loads(c.read("data/local/config.json.bak"))["poll_interval"], 30)
        self.assertEqual(c.mode("data/local/config.json.bak"), 0o600)

    def test_21_kotarou_config_web_moved_aside(self):
        c = self.c
        c.write("system/etc/init/config_web.rc",
                "service config_web /usr/bin/python /data/local/config_web.py\n")
        c.write("data/local/config_web.py", "# kotarou2211 web panel\n")
        c.boot()
        c.run()
        self.assertInstalled(c, "installed with 1 warning")
        self.assertTrue(c.exists("data/local/cubej1-fixed/foreign/config_web.rc"))
        self.assertIn("kotarou2211", c.result)

    def test_25_no_ntp_server_warns(self):
        c = self.c
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789", ntp_server="")
        c.run()
        self.assertInstalled(c, "installed with 1 warning")
        self.assertIn("ntp_server is not set", c.result)

    def test_23_wifi_on_cube_rewritten_from_stick(self):
        c = self.c
        c.run()
        c.write("data/misc/wifi/wpa_supplicant.conf",
                'ctrl_interface=/data/misc/wifi/sockets\nnetwork={\n ssid="changed"\n psk="other-pass1"\n}\n')
        c.boot()
        c.run()
        self.assertInstalled(c)
        self.assertIn('ssid="home-ap"', c.read("data/misc/wifi/wpa_supplicant.conf"))

    def test_24_bad_webui_port_warns_and_uses_8080(self):
        c = self.c
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789", webui_port=1000)
        c.run()
        self.assertIn("ignored invalid webui_port", c.result)
        self.assertIn("p2p+:8080", c.read("system/etc/iptables_firewall.conf"))
        self.assertNotIn("p2p+:1000", c.read("system/etc/iptables_firewall.conf"))

    def test_22_custom_webui_port_firewalled_and_no_password_warns(self):
        c = self.c
        c.set_config(br_id="0123456789ABCDEF0123456789ABCDEF", br_pwd="XYZ123456789",
                     webui_port=9090, webui_password="")
        c.run()
        self.assertIn("p2p+:9090", c.read("system/etc/iptables_firewall.conf"))
        self.assertIn("web UI stays off", c.result)
        self.assertIn("installed with 1 warning", c.result.splitlines()[1])


for _sh in SHELLS:
    _name = "Test_" + _sh[0]
    globals()[_name] = type(_name, (InstallerStates, unittest.TestCase), {"SHELL": _sh})


if __name__ == "__main__":
    unittest.main()
