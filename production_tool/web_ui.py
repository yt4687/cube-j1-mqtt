#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
web_ui.py - small web UI for the Cube J1 (log viewer + settings editor).

  http://<cube-ip>:8080/        (port: config.json "webui_port")

- Basic authentication is required. The UI does not start until
  "webui_password" (8+ characters) is set in config.json.
- Logs: mqtt_bridge.log, cube_guard.log, install.log (and the rotated .1).
- Settings: every key of config.json, secrets included (shown as plain text,
  by the owner's choice). Input is checked before saving; the old file is
  kept as config.json.bak; only the services affected are restarted.
- POSTs carry a per-process token (stops other sites from submitting the
  form through a browser that has the Basic credentials cached).
- The pairing-AP side of the Cube is firewalled by the installer.

Python 2.7 standard library only (also runs on Python 3 for tests).
"""

from __future__ import print_function

import base64
import binascii
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback

try:                                    # Python 2.7 (the Cube)
    import BaseHTTPServer as http_server
    import SocketServer as socketserver
    from urlparse import urlparse, parse_qs
except ImportError:                     # Python 3 (tests)
    import http.server as http_server
    import socketserver
    from urllib.parse import urlparse, parse_qs

PY2 = sys.version_info[0] < 3


def html_escape(s):
    """Escapes both quote characters (attributes here use single quotes)."""
    return (u(s).replace(u"&", u"&amp;").replace(u"<", u"&lt;").replace(u">", u"&gt;")
            .replace(u'"', u"&quot;").replace(u"'", u"&#39;"))

CONFIG_PATH = "/data/local/config.json"
LOCAL = "/data/local"
LOG_PATH = "/data/local/web_ui.log"
LOCK_NAME = "\0cubej1_web_ui"
PYTHON = "/usr/bin/python"

LOG_FILES = [
    ("bridge", u"ブリッジ (mqtt_bridge.log)", "mqtt_bridge.log"),
    ("guard", u"時刻合わせ・adb監視 (cube_guard.log)", "cube_guard.log"),
    ("install", u"インストーラ (install.log)", "cubej1-fixed/install.log"),
    ("webui", u"Web UI (web_ui.log)", "web_ui.log"),
]

SERVICES = {
    "mqtt_ha_bridge": "mqtt_bridge.py",
    "cubej_guard": "cube_guard.py",
}

# key, label, kind, help, restart targets
FIELDS = [
    ("br_id", u"Bルート認証ID", "text", u"英数32文字", ["mqtt_ha_bridge"]),
    ("br_pwd", u"Bルートパスワード", "text", u"英数12文字", ["mqtt_ha_bridge"]),
    ("mqtt_host", u"MQTTブローカー", "text", u"IPアドレスかホスト名", ["mqtt_ha_bridge"]),
    ("mqtt_port", u"MQTTポート", "int", u"1〜65535(通常 1883)", ["mqtt_ha_bridge"]),
    ("mqtt_user", u"MQTTユーザー", "text", u"使わないなら空", ["mqtt_ha_bridge"]),
    ("mqtt_pass", u"MQTTパスワード", "text", u"使わないなら空", ["mqtt_ha_bridge"]),
    ("device_id", u"デバイスID", "text", u"英数字・_・-(HAのエンティティIDに使う)", ["mqtt_ha_bridge"]),
    ("poll_interval", u"取得間隔(秒)", "int", u"10〜3600", ["mqtt_ha_bridge"]),
    ("mqtt_keepalive", u"MQTT keepalive(秒)", "int", u"30〜600", ["mqtt_ha_bridge"]),
    ("erxudp_timeout", u"応答待ち(秒)", "int", u"5〜60", ["mqtt_ha_bridge"]),
    ("rejoin_after_timeouts", u"再接続までの無応答回数", "int", u"1〜20", ["mqtt_ha_bridge"]),
    ("log_max_bytes", u"ブリッジのログ上限(バイト)", "int", u"100000〜20000000", ["mqtt_ha_bridge"]),
    ("serial_port", u"シリアルポート", "text", u"通常は /dev/ttyS1", ["mqtt_ha_bridge"]),
    ("ntp_server", u"NTPサーバー", "text", u"IPアドレスかホスト名(空なら時刻合わせをしない)", ["cubej_guard"]),
    ("ntp_step_threshold", u"時計を合わせるずれ(秒)", "float", u"0.5以上", ["cubej_guard"]),
    ("adb_mode", u"adb(ネットワーク経由)", "choice", u"persistent=常に有効 / boot=この起動中だけ / off=無効。変えると adbd を再起動するので、つながっている adb は切れます", ["cubej_guard", "adb"]),
    ("webui_user", u"Web UI ユーザー名", "text", u"英数字・_・-", ["webui"]),
    ("webui_password", u"Web UI パスワード", "text", u"8文字以上", ["webui"]),
    ("webui_port", u"Web UI ポート", "int", u"1024〜65535(通常 8080)", ["webui"]),
]

DEFAULTS = {
    "mqtt_port": 1883, "mqtt_user": "", "mqtt_pass": "", "device_id": "cubej1",
    "poll_interval": 60, "mqtt_keepalive": 120, "erxudp_timeout": 15,
    "rejoin_after_timeouts": 3, "log_max_bytes": 1000000, "serial_port": "/dev/ttyS1",
    "ntp_server": "", "ntp_step_threshold": 60, "adb_mode": "persistent",
    "webui_user": "admin", "webui_password": "", "webui_port": 8080,
}

HOST_RE = re.compile(r"^[A-Za-z0-9.:-]{1,253}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
INT_RANGES = {
    "mqtt_port": (1, 65535), "poll_interval": (10, 3600), "mqtt_keepalive": (30, 600),
    "erxudp_timeout": (5, 60), "rejoin_after_timeouts": (1, 20),
    "log_max_bytes": (100000, 20000000), "webui_port": (1024, 65535),
}

_log_lock = threading.Lock()

# The Cube keeps UTC; logs are written in Japan time (fixed, by the owner's
# choice). A POSIX TZ string needs no tzdata on the device.
TZ_JST = "JST-9"


def use_jst():
    os.environ["TZ"] = TZ_JST
    if hasattr(time, "tzset"):
        time.tzset()



def log(msg):
    line = "[{}] {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    with _log_lock:
        try:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 300000:
                os.rename(LOG_PATH, LOG_PATH + ".1")
            with open(LOG_PATH, "a") as f:
                f.write(line)
        except Exception:
            sys.stderr.write(line)


def u(s):
    """Text as unicode on both Python versions."""
    if isinstance(s, bytes):
        return s.decode("utf-8", "replace")
    return u"{}".format(s)


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

def load_config():
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    out = dict(DEFAULTS)
    out.update(cfg)
    return out


def validate(form, current):
    """form: dict key -> submitted text. Returns (new_config, errors)."""
    new = dict(current)
    errors = {}
    for key, label, kind, _help, _r in FIELDS:
        raw = form.get(key, u"")
        raw = u(raw) if key in ("mqtt_pass", "webui_password") else u(raw).strip()
        if any(ord(c) < 32 for c in raw):
            errors[key] = u"制御文字は使えません"
            continue
        if kind == "int":
            try:
                v = int(raw)
            except ValueError:
                errors[key] = u"数字で入力してください"
                continue
            lo, hi = INT_RANGES[key]
            if not lo <= v <= hi:
                errors[key] = u"{}〜{} の範囲で入力してください".format(lo, hi)
                continue
            new[key] = v
        elif kind == "float":
            try:
                v = float(raw)
            except ValueError:
                errors[key] = u"数字で入力してください"
                continue
            if v < 0.5:
                errors[key] = u"0.5 以上にしてください"
                continue
            new[key] = v
        elif kind == "choice":
            if raw not in ("persistent", "boot", "off"):
                errors[key] = u"persistent / boot / off から選んでください"
                continue
            new[key] = raw
        else:
            new[key] = raw
    checks = [
        ("br_id", lambda v: re.match(r"^[0-9A-Za-z]{32}$", v), u"英数32文字で入力してください"),
        ("br_pwd", lambda v: re.match(r"^[0-9A-Za-z]{12}$", v), u"英数12文字で入力してください"),
        ("mqtt_host", lambda v: HOST_RE.match(v) and not v.startswith("-"), u"IPアドレスかホスト名を入力してください"),
        ("ntp_server", lambda v: v == u"" or (HOST_RE.match(v) and not v.startswith("-")), u"IPアドレスかホスト名を入力してください(空でもよい)"),
        ("device_id", lambda v: ID_RE.match(v), u"英数字・_・- で64文字までにしてください"),
        ("webui_user", lambda v: ID_RE.match(v), u"英数字・_・- で64文字までにしてください"),
        ("webui_password", lambda v: len(v) >= 8, u"8文字以上にしてください"),
        ("serial_port", lambda v: re.match(r"^/dev/[A-Za-z0-9_/-]+$", v), u"/dev/ で始まるパスにしてください"),
    ]
    for key, ok, msg in checks:
        if key not in errors and not ok(u(new.get(key, u""))):
            errors[key] = msg
    if "webui_port" not in errors and new.get("webui_port") in (5555, 1883, 8883):
        errors["webui_port"] = u"ほかのサービスと重なるポートは使えません"
    return new, errors


SAMPLE_BR = (("br_id", "0" * 32), ("br_pwd", "0123456789AB"))


def sample_warnings(cfg):
    """Same sample-value check as the installer (saved, but pointed out)."""
    out = []
    for key, sample in SAMPLE_BR:
        if u(cfg.get(key, u"")) == sample:
            out.append(u"{} は見本の値のままです。電力の取得は止まったままになります。".format(key))
    return out


def valid_port(value):
    """The port to listen on: falls back to 8080 like the installer does."""
    try:
        p = int(value)
    except Exception:
        return 8080
    if not INT_RANGES["webui_port"][0] <= p <= INT_RANGES["webui_port"][1] or p in (5555, 1883, 8883):
        return 8080
    return p


FW_CHECK_INTERVAL = 600


def ensure_firewall(port):
    """Refuse this port on the pairing-AP side (p2p+), IPv4 and IPv6.
    The installer writes the persistent policy; this covers a port changed in
    the web UI and the stock firewall script flushing INPUT at boot."""
    added = []
    for cmd in ("iptables", "ip6tables"):
        try:
            listing = os.popen("{} -L INPUT -n -v 2>/dev/null".format(cmd)).read()
        except Exception:
            listing = ""
        if any("p2p+" in l and "dpt:{}".format(port) in l and "REJECT" in l
               for l in listing.splitlines()):
            continue
        rc = run("{} -I INPUT -i p2p+ -p tcp --dport {} -j REJECT".format(cmd, port))
        added.append("{}={}".format(cmd, rc))
    if added:
        log("pairing-AP firewall rule for port {} added ({})".format(port, ", ".join(added)))
    return added


def firewall_loop(port):
    while True:
        try:
            ensure_firewall(port)
        except Exception as e:
            log("firewall check error: {}".format(e))
        time.sleep(FW_CHECK_INTERVAL)


def changed_targets(old, new):
    targets = []
    for key, _l, _k, _h, restart in FIELDS:
        if old.get(key) != new.get(key):
            for t in restart:
                if t not in targets:
                    targets.append(t)
    return targets


def save_config(new):
    tmp = CONFIG_PATH + ".webtmp"
    data = json.dumps(new, indent=4, sort_keys=True, ensure_ascii=False)
    if not isinstance(data, bytes):
        data = data.encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    with open(tmp) as f:
        json.load(f)                     # read back before replacing
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "rb") as src:
            old = src.read()
        fd = os.open(CONFIG_PATH + ".bak", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, old)
        finally:
            os.close(fd)
        os.chmod(CONFIG_PATH + ".bak", 0o600)
    os.rename(tmp, CONFIG_PATH)


# ---------------------------------------------------------------------------
# services
# ---------------------------------------------------------------------------

def getprop(name):
    try:
        return os.popen("getprop {} 2>/dev/null".format(name)).read().strip()
    except Exception:
        return ""


def pids_of(path):
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open("/proc/{}/cmdline".format(d), "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except Exception:
            continue
        if path in cmd and int(d) != os.getpid():
            out.append(int(d))
    return out


def service_state(name):
    script = os.path.join(LOCAL, SERVICES[name])
    return u"動作中" if pids_of(script) else u"停止"


def run(cmd):
    return subprocess.call(cmd, shell=True,
                           stdout=open(os.devnull, "w"), stderr=subprocess.STDOUT)


def restart_service(name):
    """stop/start through init; if init does not know the service yet
    (first install, rc not read until the next boot), start it directly."""
    script = os.path.join(LOCAL, SERVICES[name])
    run("stop {}".format(name))
    time.sleep(1)
    for pid in pids_of(script):
        try:
            os.kill(pid, 15)
        except Exception:
            pass
    time.sleep(1)
    run("start {}".format(name))
    time.sleep(2)
    if getprop("init.svc." + name) == "running":
        return u"再起動しました"
    subprocess.Popen([PYTHON, script], stdout=open(os.devnull, "w"),
                     stderr=subprocess.STDOUT, close_fds=True,
                     preexec_fn=os.setsid)
    return u"直接起動しました(次回の起動から init が管理します)"


def apply_adb(mode):
    want = {"persistent": ("5555", "5555"), "boot": ("5555", "-1"), "off": ("-1", "-1")}[mode]
    run("setprop service.adb.tcp.port {}".format(want[0]))
    run("setprop persist.adb.tcp.port {}".format(want[1]))
    if want[0] == "5555":
        run("setprop persist.sys.usb.config mtp,adb")
    run("stop adbd; sleep 1; start adbd")
    return u"adb を {} にしました(adbd を再起動。つながっていた adb は切れます)".format(mode)


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------

def tail(path, lines):
    """Last `lines` lines of a file (None = whole file), read from the end."""
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        if lines is None:
            data = f.read()
        else:
            f.seek(0, 2)
            size = f.tell()
            block, data = 8192, b""
            while size > 0 and data.count(b"\n") <= lines:
                step = min(block, size)
                size -= step
                f.seek(size)
                data = f.read(step) + data
            data = b"\n".join(data.split(b"\n")[-(lines + 1):])
    return data.decode("utf-8", "replace")


def log_path(key, old):
    for k, _label, rel in LOG_FILES:
        if k == key:
            return os.path.join(LOCAL, rel) + (".1" if old else "")
    return None


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

CSS = u"""
body{font-family:sans-serif;margin:0;background:#f4f5f7;color:#222}
header{background:#24323f;color:#fff;padding:10px 16px}
header a{color:#fff;margin-right:16px;text-decoration:none;font-weight:bold}
header .st{float:right;font-size:13px;opacity:.85}
main{padding:16px;max-width:1100px;margin:auto}
pre{background:#111;color:#ddd;padding:12px;overflow:auto;font-size:12px;
    white-space:pre-wrap;word-break:break-all;max-height:70vh}
table{border-collapse:collapse;width:100%;background:#fff}
td{padding:6px 8px;border-bottom:1px solid #e3e3e3;vertical-align:top}
td.l{width:30%;font-weight:bold}
input,select{width:100%;padding:6px;box-sizing:border-box;font-family:monospace}
.help{color:#666;font-size:12px}.err{color:#c00;font-size:13px}
.msg{background:#e8f5e9;border:1px solid #9c9;padding:10px;margin-bottom:12px}
.bad{background:#fdecea;border:1px solid #e99;padding:10px;margin-bottom:12px}
button{padding:8px 20px;font-size:15px;margin-top:12px}
.bar a{margin-right:10px}
"""


def page(title, body, refresh=None):
    head = u'<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    if refresh:
        head += u'<meta http-equiv="refresh" content="{}">'.format(int(refresh))
    status = u" / ".join(u"{}: {}".format(n, service_state(n)) for n in sorted(SERVICES))
    return (u"<!DOCTYPE html><html lang='ja'><head>{}<title>Cube J1 - {}</title><style>{}</style></head>"
            u"<body><header><a href='/logs'>ログ</a><a href='/settings'>設定</a>"
            u"<span class='st'>{}</span></header><main><h2>{}</h2>{}</main></body></html>").format(
        head, html_escape(title), CSS, html_escape(status), html_escape(title), body)


def logs_body(key, lines_opt, old, refresh):
    links = []
    for k, label, _rel in LOG_FILES:
        mark = u"<b>{}</b>" if k == key else u"{}"
        links.append(u"<a href='/logs?file={}&lines={}'>{}</a>".format(
            k, lines_opt, mark.format(html_escape(label))))
    opts = []
    for n, label in (("100", u"末尾100行"), ("500", u"末尾500行"), ("all", u"全部")):
        b = u"<b>{}</b>" if n == lines_opt else u"{}"
        opts.append(u"<a href='/logs?file={}&lines={}{}'>{}</a>".format(
            key, n, "&old=1" if old else "", b.format(label)))
    extra = [
        u"<a href='/logs?file={}&lines={}{}'>{}</a>".format(
            key, lines_opt, "" if old else "&old=1",
            u"現在のログに戻る" if old else u"ひとつ前のログ(.1)"),
        u"<a href='/logs?file={}&lines={}{}{}'>{}</a>".format(
            key, lines_opt, "&old=1" if old else "", "" if refresh else "&refresh=10",
            u"自動更新を止める" if refresh else u"10秒ごとに自動更新"),
        u"<a href='/download?file={}{}'>ダウンロード</a>".format(key, "&old=1" if old else ""),
    ]
    path = log_path(key, old)
    text = tail(path, None if lines_opt == "all" else int(lines_opt))
    content = u"<p class='help'>ファイルがありません: {}</p>".format(html_escape(path)) if text is None \
        else u"<pre>{}</pre>".format(html_escape(text))
    return (u"<p class='bar'>{}</p><p class='bar'>{}</p><p class='bar'>{}</p>{}"
            u"<p class='help'>ログの文言は英語です。</p>").format(
        u" | ".join(links), u" | ".join(opts), u" | ".join(extra), content)


def settings_body(cfg, token, errors=None, messages=None, bad=None):
    rows = []
    for key, label, kind, help_text, _r in FIELDS:
        val = cfg.get(key, u"")
        if kind == "choice":
            field = u"<select name='{}'>{}</select>".format(key, u"".join(
                u"<option value='{0}'{1}>{0}</option>".format(o, " selected" if val == o else "")
                for o in ("persistent", "boot", "off")))
        else:
            field = u"<input name='{}' value='{}' autocomplete='off' spellcheck='false'>".format(
                key, html_escape(u(val)))
        err = u"<div class='err'>{}</div>".format(html_escape(errors[key])) if errors and key in errors else u""
        rows.append(u"<tr><td class='l'>{}<div class='help'>{}</div></td><td>{}{}</td></tr>".format(
            html_escape(label), html_escape(help_text), field, err))
    head = u""
    if messages:
        head += u"<div class='msg'>{}</div>".format(u"<br>".join(html_escape(m) for m in messages))
    if bad:
        head += u"<div class='bad'>{}</div>".format(html_escape(bad))
    return (u"{}<form method='post' action='/settings'><input type='hidden' name='token' value='{}'>"
            u"<table>{}</table><button type='submit'>保存して反映</button></form>"
            u"<p class='help'>保存すると、変わった項目に関係するサービスだけを再起動します。"
            u"前の設定は config.json.bak に残ります。Wi-Fi の設定はここでは変えられません。</p>").format(
        head, token, u"".join(rows))


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class State(object):
    token = binascii.hexlify(os.urandom(16)).decode()
    failures = {}             # ip -> (count, first_time)
    restart_self = None       # callable, set in main()
    lock = threading.Lock()


PAIRING_AP_PREFIX = "192.168.100."   # gndctrl's Wi-Fi Direct pairing AP
MAX_FAILS = 5
BLOCK_SECONDS = 300


class Handler(http_server.BaseHTTPRequestHandler):
    server_version = "CubeJ1WebUI"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    # -- helpers --------------------------------------------------------
    def send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        data = body.encode("utf-8") if not isinstance(body, bytes) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        ip = self.client_address[0]
        now = time.time()
        if ip.startswith(PAIRING_AP_PREFIX):
            # second line of defence next to the installer's firewall
            self.send(403, page(u"利用できません", u"<p>ペアリング用 AP からは使えません。</p>"))
            return False
        with State.lock:
            count, last = State.failures.get(ip, (0, now))
            if now - last >= BLOCK_SECONDS:
                State.failures.pop(ip, None)          # 5 minutes after the last failure
            elif count >= MAX_FAILS:
                self.send(429, page(u"しばらく待ってください",
                                    u"<p>ログインの失敗が続いたため、最後の失敗から5分間は受け付けません。</p>"))
                return False
        try:
            cfg = load_config()
        except Exception:
            self.send(500, page(u"エラー", u"<p>config.json を読めません。</p>"))
            return False
        want = u"{}:{}".format(cfg.get("webui_user") or "admin", cfg.get("webui_password") or "")
        header = self.headers.get("Authorization", "")
        ok = False
        if header.startswith("Basic ") and cfg.get("webui_password"):
            try:
                got = base64.b64decode(header[6:].strip()).decode("utf-8")
                ok = _same(got, want)
            except Exception:
                ok = False
        if ok:
            with State.lock:
                State.failures.pop(ip, None)
            return True
        if header:
            with State.lock:
                count, _last = State.failures.get(ip, (0, now))
                State.failures[ip] = (count + 1, now)
            log("login failed from {}".format(ip))
        self.send(401, page(u"ログインが必要です", u"<p>ユーザー名とパスワードを入力してください。</p>"),
                  headers={"WWW-Authenticate": 'Basic realm="Cube J1", charset="UTF-8"'})
        return False

    def query(self):
        q = parse_qs(urlparse(self.path).query)
        return dict((k, v[0]) for k, v in q.items())

    # -- GET --------------------------------------------------------------
    def do_GET(self):
        try:
            if not self.authorized():
                return
            path = urlparse(self.path).path
            q = self.query()
            if path == "/":
                self.send(302, u"", headers={"Location": "/logs"})
            elif path == "/logs":
                key = q.get("file", "bridge")
                if log_path(key, False) is None:
                    key = "bridge"
                lines = q.get("lines", "100")
                if lines not in ("100", "500", "all"):
                    lines = "100"
                old = q.get("old") == "1"
                refresh = q.get("refresh") == "10"
                self.send(200, page(u"ログ", logs_body(key, lines, old, refresh),
                                    refresh=10 if refresh else None))
            elif path == "/download":
                p = log_path(q.get("file", ""), q.get("old") == "1")
                if not p or not os.path.exists(p):
                    self.send(404, page(u"ありません", u"<p>ログファイルがありません。</p>"))
                    return
                with open(p, "rb") as f:
                    data = f.read()
                self.send(200, data, "text/plain; charset=utf-8",
                          {"Content-Disposition": "attachment; filename=\"{}\"".format(os.path.basename(p))})
            elif path == "/settings":
                self.send(200, page(u"設定", settings_body(load_config(), State.token)))
            else:
                self.send(404, page(u"ありません", u"<p>そのページはありません。</p>"))
        except Exception:
            log("GET error: " + traceback.format_exc())
            self.send(500, page(u"エラー", u"<p>エラーが起きました。web_ui.log を見てください。</p>"))

    # -- POST -------------------------------------------------------------
    def do_POST(self):
        try:
            if not self.authorized():
                return
            if urlparse(self.path).path != "/settings":
                self.send(404, page(u"ありません", u""))
                return
            n = int(self.headers.get("Content-Length", "0") or 0)
            if n > 65536:
                self.send(413, page(u"大きすぎます", u""))
                return
            raw = self.rfile.read(n)
            if not PY2:
                # Python 3 parse_qs decodes %XX as UTF-8 itself
                raw = raw.decode("utf-8", "replace")
            # on Python 2 the bytes are parsed first and decoded afterwards,
            # otherwise %E3%81%82 would turn into Latin-1 characters
            form = dict((u(k), u(v[0])) for k, v in
                        parse_qs(raw, keep_blank_values=True).items())
            if not _same(form.get("token", u""), State.token):
                log("settings POST with a bad token from {}".format(self.client_address[0]))
                self.send(403, page(u"送信できません", u"<p>画面を開き直してから保存してください。</p>"))
                return
            current = load_config()
            new, errors = validate(form, current)
            if errors:
                self.send(200, page(u"設定", settings_body(
                    new, State.token, errors, bad=u"入力に誤りがあります。赤い項目を直してください(保存していません)。")))
                return
            targets = changed_targets(current, new)
            if not targets:
                self.send(200, page(u"設定", settings_body(new, State.token, messages=[u"変更はありません。"])))
                return
            save_config(new)
            changed = [k for k, _l, _kd, _h, _r in FIELDS if current.get(k) != new.get(k)]
            log("settings saved from {}: {}".format(self.client_address[0], ", ".join(changed)))
            msgs = [u"保存しました(変更: {})。".format(u", ".join(changed))] + sample_warnings(new)
            for t in targets:
                if t in SERVICES:
                    msgs.append(u"{}: {}".format(t, restart_service(t)))
                elif t == "adb":
                    msgs.append(apply_adb(new["adb_mode"]))
            if "webui" in targets:
                msgs.append(u"Web UI の設定を変えたので、Web UI を再起動します。新しいユーザー名・パスワード・ポートで開き直してください。")
            self.send(200, page(u"設定", settings_body(new, State.token, messages=msgs)))
            if "webui" in targets and State.restart_self:
                threading.Timer(1.0, State.restart_self).start()
        except Exception:
            log("POST error: " + traceback.format_exc())
            self.send(500, page(u"エラー", u"<p>エラーが起きました。web_ui.log を見てください。</p>"))


def _same(a, b):
    """Comparison whose time does not depend on where the strings differ."""
    a, b = u(a).encode("utf-8"), u(b).encode("utf-8")
    if len(a) != len(b):
        return False
    r = 0
    for x, y in zip(bytearray(a), bytearray(b)):
        r |= x ^ y
    return r == 0


class Server(socketserver.ThreadingMixIn, http_server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def acquire_instance_lock():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    while True:
        try:
            s.bind(LOCK_NAME)
            return s
        except socket.error:
            log("another web_ui is running; waiting")
            time.sleep(60)


def main():
    use_jst()
    lock = acquire_instance_lock()
    while True:
        try:
            cfg = load_config()
        except Exception as e:
            log("config.json unreadable ({}); retry in 5 min".format(e))
            time.sleep(300)
            continue
        if len(u(cfg.get("webui_password") or "")) >= 8:
            break
        log("webui_password not set (8+ characters needed); web UI stays off")
        time.sleep(300)
    port = valid_port(cfg.get("webui_port"))
    if str(port) != str(cfg.get("webui_port")):
        log("webui_port {!r} is not usable; using 8080".format(cfg.get("webui_port")))
    t = threading.Thread(target=firewall_loop, args=(port,))
    t.daemon = True
    t.start()
    httpd = Server(("0.0.0.0", port), Handler)

    def restart_self():
        """Re-exec in place: works under init and when started directly."""
        log("restarting for new web UI settings")
        httpd.server_close()
        lock.close()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    State.restart_self = restart_self
    log("web UI listening on port {}".format(port))
    httpd.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("FATAL: " + traceback.format_exc())
        time.sleep(30)
        sys.exit(1)
