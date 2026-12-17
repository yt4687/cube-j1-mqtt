#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
install_helper.py - text processing for the production_tool installer.

The installer is a /system/bin/sh script; anything that needs real parsing
(JSON, rc files, firewall script patching, NTP / TCP probes) is done here so
the shell part stays simple. Python 2.7 standard library only.

Every command writes its result to stdout as KEY=VALUE lines whose values
contain only [A-Za-z0-9._:-] so the shell can `eval` them safely, or writes
an output file. Exit status 0 = ok, 2 = input not usable, 1 = error.
"""

from __future__ import print_function

import json
import re
import socket
import sys
import time

SAFE = re.compile(r"^[A-Za-z0-9._:-]*$")
HOST_RE = re.compile(r"^[A-Za-z0-9.:-]{1,253}$")


def out(key, value):
    value = str(value)
    if not SAFE.match(value):
        value = "invalid"
    print("{}={}".format(key, value))


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


# ---------------------------------------------------------------------------
# config.json
# ---------------------------------------------------------------------------

def check_config(path):
    """CFG_VALID: JSON readable and MQTT host usable.
    BR_VALID: B-route ID / password look real (not the sample values)."""
    try:
        cfg = json.loads(read(path))
        if not isinstance(cfg, dict):
            raise ValueError("not an object")
    except Exception as e:
        out("CFG_VALID", 0)
        out("CFG_REASON", "json_error")
        sys.stderr.write("config.json: {}\n".format(e))
        return 2
    reasons = []
    host = str(cfg.get("mqtt_host", ""))
    if not HOST_RE.match(host) or host.startswith("-"):
        reasons.append("mqtt_host")
    try:
        port = int(cfg.get("mqtt_port", 1883))
        if not 1 <= port <= 65535:
            raise ValueError
    except Exception:
        reasons.append("mqtt_port")
        port = 1883
    br_id = str(cfg.get("br_id", ""))
    br_pwd = str(cfg.get("br_pwd", ""))
    br_ok = bool(re.match(r"^[0-9A-Za-z]{32}$", br_id)) and \
        bool(re.match(r"^[0-9A-Za-z]{12}$", br_pwd)) and \
        br_id != "0" * 32 and br_pwd != "0123456789AB"
    adb_mode = str(cfg.get("adb_mode", "persistent"))
    if adb_mode not in ("persistent", "boot", "off"):
        reasons.append("adb_mode")
        adb_mode = "persistent"
    ntp = str(cfg.get("ntp_server", "") or "")
    if ntp and (not HOST_RE.match(ntp) or ntp.startswith("-")):
        reasons.append("ntp_server")
        ntp = ""
    ntp = ntp or "none"                 # "none" = not set: clock sync off
    try:
        wport = int(cfg.get("webui_port", 8080))
        if not 1024 <= wport <= 65535 or wport in (5555, 1883, 8883):
            raise ValueError
    except Exception:
        reasons.append("webui_port")
        wport = 8080              # web_ui.py falls back to 8080 the same way
    out("CFG_VALID", 0 if ("mqtt_host" in reasons) else 1)
    out("CFG_REASON", ",".join(reasons) if reasons else "ok")
    out("BR_VALID", 1 if br_ok else 0)
    out("MQTT_HOST", host if "mqtt_host" not in reasons else "invalid")
    out("MQTT_PORT", port)
    out("MQTT_SAMPLE", 1 if host == "192.168.1.254" else 0)
    pw = cfg.get("webui_password") or ""
    out("WEBUI_PORT", wport)
    out("WEBUI_PW_OK", 1 if len(u"{}".format(pw)) >= 8 else 0)
    out("ADB_MODE", adb_mode)
    out("NTP_SERVER", ntp)
    return 0


# ---------------------------------------------------------------------------
# wpa_supplicant.conf
# ---------------------------------------------------------------------------

def check_wifi(path):
    """WIFI_VALID=1 only if every network block has a real SSID and a
    WPA-PSK passphrase of 8-63 characters (or 64 hex), and none is the
    sample 'ssid' / 'password'."""
    try:
        text = read(path)
    except Exception:
        out("WIFI_VALID", 0)
        out("WIFI_REASON", "missing")
        return 2
    blocks = re.findall(r"network\s*=\s*\{(.*?)\}", text, re.S)
    if not blocks:
        out("WIFI_VALID", 0)
        out("WIFI_REASON", "no_network")
        return 2
    for b in blocks:
        ssid = re.search(r'^\s*ssid\s*=\s*"(.*)"\s*$', b, re.M)
        psk = re.search(r'^\s*psk\s*=\s*(".*"|[0-9A-Fa-f]{64})\s*$', b, re.M)
        if not ssid or not ssid.group(1) or ssid.group(1) == "ssid":
            out("WIFI_VALID", 0)
            out("WIFI_REASON", "ssid")
            return 2
        if re.search(r"key_mgmt\s*=\s*NONE", b):
            continue
        if not psk:
            out("WIFI_VALID", 0)
            out("WIFI_REASON", "psk")
            return 2
        p = psk.group(1)
        if p.startswith('"'):
            p = p[1:-1]
            if not 8 <= len(p) <= 63 or p == "password":
                out("WIFI_VALID", 0)
                out("WIFI_REASON", "psk")
                return 2
    if "ctrl_interface" not in text:
        out("WIFI_VALID", 0)
        out("WIFI_REASON", "ctrl_interface")
        return 2
    out("WIFI_VALID", 1)
    out("WIFI_REASON", "ok")
    return 0


# ---------------------------------------------------------------------------
# init .rc files
# ---------------------------------------------------------------------------

def services_in(text):
    return re.findall(r"^service\s+(\S+)", text, re.M)


def disable_rc(src, dst):
    """Copy an rc file with every service block marked `disabled`, and with
    `start`/`restart` of those services commented out (an `on property:`
    trigger that restarts a disabled service would otherwise start it)."""
    text = read(src)
    names = services_in(text)
    if not names:
        return 2
    lines, out_lines, in_service, has_disabled = text.splitlines(), [], False, False

    def close_block():
        if in_service and not has_disabled:
            out_lines.append("    disabled")

    for line in lines:
        s = line.strip()
        if re.match(r"^(service|on|import)\s", line):
            close_block()
            in_service = line.startswith("service")
            has_disabled = False
            out_lines.append(line)
            continue
        if in_service and s == "disabled":
            has_disabled = True
        m = re.match(r"^\s*(start|restart)\s+(\S+)\s*$", line)
        if m and m.group(2) in names:
            out_lines.append("#cubej1-fixed# " + line)
            continue
        out_lines.append(line)
    close_block()
    write(dst, "\n".join(out_lines) + "\n")
    out("SERVICES", ",".join(names))
    return 0


def restock_rc(src, dst):
    """Best-effort stock copy from a file another tool may have edited:
    drop `disabled` lines and our own comment markers. Stock Cube J1 rc
    files for the services we touch run at boot, so none has `disabled`."""
    text = read(src)
    changed = False
    res = []
    for line in text.splitlines():
        if line.strip() == "disabled":
            changed = True
            continue
        if line.startswith("#cubej1-fixed# "):
            line = line[len("#cubej1-fixed# "):]
            changed = True
        res.append(line)
    write(dst, "\n".join(res) + "\n")
    out("RESTOCKED", 1 if changed else 0)
    return 0


# ---------------------------------------------------------------------------
# firewall (stock iptables_firewall.sh + .conf)
# ---------------------------------------------------------------------------

def set_policy(src, dst, policy):
    if not re.match(r"^[A-Za-z0-9+:,]*$", policy):
        return 2
    text = read(src)
    if re.search(r"^POLICY=", text, re.M):
        text = re.sub(r'^POLICY=.*$', 'POLICY="{}"'.format(policy), text, flags=re.M)
    else:
        text = text.rstrip("\n") + '\nPOLICY="{}"\n'.format(policy)
    write(dst, text)
    return 0


def restock_policy(src, dst):
    """Our (and nekomami-create's) policy only lists p2p+ entries. If the
    file carries such a policy, the stock value was the empty policy."""
    text = read(src)
    m = re.search(r'^POLICY="([^"]*)"', text, re.M)
    if m and m.group(1) and all(x.startswith("p2p+:") for x in m.group(1).split(",")):
        text = re.sub(r'^POLICY=.*$', 'POLICY=""', text, flags=re.M)
        out("RESTOCKED", 1)
    else:
        out("RESTOCKED", 0)
    write(dst, text)
    return 0


def patch_fw_sh(src, dst):
    """Mirror the stock script's INPUT rules into ip6tables (adb listens on
    :::5555, so IPv4-only rules are bypassed over IPv6 link-local).
    Idempotent: lines already mirrored are not doubled."""
    text = read(src)
    if "ip6tables" in text:
        write(dst, text)
        out("PATCHED", "already")
        return 0
    res, n = [], 0
    for line in text.splitlines():
        res.append(line)
        m = re.match(r"^(\s*)iptables\s+(--flush INPUT|-F INPUT|-I INPUT .*-j REJECT.*|-A INPUT .*-j REJECT.*)$", line)
        if m:
            res.append("{}ip6tables {}".format(m.group(1), m.group(2)))
            n += 1
    if n == 0:
        out("PATCHED", 0)
        return 2
    write(dst, "\n".join(res) + "\n")
    out("PATCHED", n)
    return 0


def restock_fw_sh(src, dst):
    text = read(src)
    res = [l for l in text.splitlines() if not re.match(r"^\s*ip6tables\s", l)]
    write(dst, "\n".join(res) + "\n")
    out("RESTOCKED", 1 if len(res) != len(text.splitlines()) else 0)
    return 0


# ---------------------------------------------------------------------------
# probes
# ---------------------------------------------------------------------------

def ntp_probe(server):
    sys.path.insert(0, sys.argv[0].rsplit("/", 1)[0] if "/" in sys.argv[0] else ".")
    try:
        import cube_guard
        offset, stratum = cube_guard.ntp_query(server, timeout=5)
        out("NTP_OK", 1)
        out("NTP_OFFSET", "{:.1f}".format(offset))
        out("NTP_STRATUM", stratum)
        return 0
    except Exception as e:
        sys.stderr.write("ntp: {}\n".format(e))
        out("NTP_OK", 0)
        return 2


def tcp_probe(host, port):
    try:
        s = socket.create_connection((host, int(port)), 5)
        s.close()
        out("TCP_OK", 1)
        return 0
    except Exception as e:
        sys.stderr.write("tcp: {}\n".format(e))
        out("TCP_OK", 0)
        return 2


COMMANDS = {
    "check-config": (check_config, 1),
    "check-wifi": (check_wifi, 1),
    "disable-rc": (disable_rc, 2),
    "restock-rc": (restock_rc, 2),
    "set-policy": (set_policy, 3),
    "restock-policy": (restock_policy, 2),
    "patch-fw-sh": (patch_fw_sh, 2),
    "restock-fw-sh": (restock_fw_sh, 2),
    "ntp-probe": (ntp_probe, 1),
    "tcp-probe": (tcp_probe, 2),
}


def main(argv):
    if len(argv) < 2 or argv[1] not in COMMANDS:
        sys.stderr.write("usage: install_helper.py {}\n".format("|".join(sorted(COMMANDS))))
        return 1
    fn, nargs = COMMANDS[argv[1]]
    args = argv[2:]
    if len(args) != nargs:
        sys.stderr.write("{} needs {} argument(s)\n".format(argv[1], nargs))
        return 1
    try:
        return fn(*args)
    except Exception as e:
        sys.stderr.write("{}: {}\n".format(argv[1], e))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
