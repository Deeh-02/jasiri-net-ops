#!/usr/bin/env python3
"""Keeps the Frankfurt server open to the routers' public IP, whatever the
provider (installed as /usr/local/bin/jasiri-allow-sync, run every minute by
jasiri-allow-sync.timer; see docs/network-health-follows-the-uplink.md).

Why: the routers log their Network Health readings to this server over
syslog (UDP 514), and its firewall (ufw) and rsyslog filter accepted only
Airtel's 102.0.27.188. On the switch to MPAPS (1 Dec 2026) every reading was
dropped for 27 hours until both were fixed by hand.

What it does, each run:
  1. asks OPS which public IP the routers' heartbeat arrives from
     (GET /network/health/sources, the shipper's token);
  2. remembers every IP seen (a backup link's IP after a failover too) for
     KEEP_DAYS, plus STATIC_IPS which are always kept;
  3. makes sure ufw allows each of them on 514/udp (syslog), 5201/tcp+udp
     (iperf) and 80/tcp (the speed-test file), adding only what is missing.
     Rules it adds carry the comment "jasiri-sync"; only those are ever
     removed (an IP not seen for KEEP_DAYS). Rules added by hand are never
     touched;
  4. rewrites /etc/rsyslog.d/10-jasiri.conf when its list of IPs changes,
     checks it with `rsyslogd -N1` (restoring the old file if that fails),
     and restarts rsyslog.

If OPS can't be reached nothing changes: it never removes anything on a
failed fetch. Python 3 standard library only. Settings come from the
environment (EnvironmentFile=/etc/jasiri/allow-sync.env):
  OPS_URL      https://<the OPS app>.onrender.com
  NH_TOKEN     the same value as the shipper's NETWORK_HEALTH_TOKEN
  STATIC_IPS   comma-separated IPs always allowed (e.g. 102.0.27.188)
  KEEP_DAYS    how long an IP no longer seen stays allowed (default 30)
"""
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

STATE_FILE = "/var/lib/jasiri-allow-sync/state.json"
RSYSLOG_CONF = "/etc/rsyslog.d/10-jasiri.conf"
PROBE_LOG = "/var/log/jasiri/probe.log"
PORTS = (("514", "udp"), ("5201", "tcp"), ("5201", "udp"), ("80", "tcp"))
COMMENT = "jasiri-sync"
MAX_IPS = 8                     # a safety cap: never open the door to a long list
FETCH_TIMEOUT_S = 15

UFW_LINE = re.compile(r"^(?:\[\s*(?P<num>\d+)\]\s+)?(?P<port>\d+)/(?P<proto>tcp|udp)\s+ALLOW(?: IN)?\s+"
                      r"(?P<src>\S+)(?:\s+#\s*(?P<comment>.*?))?\s*$")


def log(message):
    print(message, flush=True)


# ---- Pure parts (tested in tests/test_frankfurt_allow_sync.py) ----

def public_ipv4(text):
    """The address if it is a public IPv4, else None."""
    try:
        address = ipaddress.ip_address((text or "").strip())
    except ValueError:
        return None
    return str(address) if address.version == 4 and address.is_global else None


def current_ips(sources):
    """The routers' public IPs OPS says are current (seen in the last minutes)."""
    found = []
    for router in (sources or {}).get("routers") or []:
        ip = public_ipv4(router.get("public_ip"))
        if ip and router.get("current") and ip not in found:
            found.append(ip)
    return found


def next_state(state, seen, now, keep_days):
    """{ip: last seen ISO}: today's IPs refreshed, ones not seen for
    keep_days dropped, at most MAX_IPS (newest kept)."""
    ips = dict((state or {}).get("ips") or {})
    for ip in seen:
        ips[ip] = now.isoformat()
    cutoff = now - timedelta(days=keep_days)
    kept = {ip: when for ip, when in ips.items() if datetime.fromisoformat(when) >= cutoff and public_ipv4(ip)}
    newest = sorted(kept.items(), key=lambda item: item[1], reverse=True)[:MAX_IPS]
    return {"ips": dict(newest)}


def allowed_ips(state, static):
    return sorted({*(state.get("ips") or {}), *(ip for ip in static if public_ipv4(ip))},
                  key=lambda ip: tuple(int(part) for part in ip.split(".")))


def parse_ufw(status_text):
    """[{num, port, proto, src, comment}] for each IPv4 ALLOW rule in
    `ufw status numbered` (num is None in plain `ufw status`)."""
    rules = []
    for line in status_text.splitlines():
        if "(v6)" in line:
            continue
        match = UFW_LINE.match(line.strip())
        if match:
            rules.append({"num": int(match["num"]) if match["num"] else None, "port": match["port"],
                          "proto": match["proto"], "src": match["src"], "comment": (match["comment"] or "").strip()})
    return rules


def ufw_plan(rules, allowed):
    """(to_add [(ip, port, proto)], to_delete [rule numbers, highest first]).
    Adds what's missing for each allowed IP; deletes only rules this tool
    added (comment) for IPs no longer allowed."""
    present = {(r["src"], r["port"], r["proto"]) for r in rules}
    to_add = [(ip, port, proto) for ip in allowed for port, proto in PORTS if (ip, port, proto) not in present]
    to_delete = sorted({r["num"] for r in rules if r["comment"] == COMMENT and r["src"] not in allowed
                        and r["num"] is not None}, reverse=True)
    return to_add, to_delete


def rsyslog_conf(allowed):
    """The receiving side of the routers' syslog: lines from these IPs only,
    written to probe.log for the shipper."""
    condition = " or ".join(f"$fromhost-ip == '{ip}'" for ip in allowed)
    return (
        "# Managed by jasiri-allow-sync (tools/frankfurt in the OPS repo): rewritten when the\n"
        "# routers' public IP changes. Edit STATIC_IPS in /etc/jasiri/allow-sync.env instead.\n"
        'module(load="imudp")\n'
        'input(type="imudp" port="514")\n'
        'template(name="jasiri" type="string" string="%timegenerated:::date-rfc3339% %fromhost-ip% %msg%\\n")\n'
        f"if {condition} then {{\n"
        f'  action(type="omfile" file="{PROBE_LOG}" template="jasiri")\n'
        "  stop\n"
        "}\n")


# ---- Doing it ----

def fetch_sources(url, token):
    request = urllib.request.Request(url.rstrip("/") + "/network/health/sources",
                                     headers={"Authorization": f"Bearer {token}", "User-Agent": "jasiri-allow-sync"})
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_S) as response:
        return json.load(response)


def run(command):
    return subprocess.run(command, capture_output=True, text=True, check=False)


def sync_ufw(allowed):
    status = run(["ufw", "status", "numbered"])
    if status.returncode != 0:
        log(f"ufw status failed: {status.stderr.strip()}")
        return
    to_add, to_delete = ufw_plan(parse_ufw(status.stdout), allowed)
    for number in to_delete:
        result = run(["ufw", "--force", "delete", str(number)])
        log(f"ufw delete #{number}: {(result.stdout or result.stderr).strip()}")
    for ip, port, proto in to_add:
        result = run(["ufw", "allow", "from", ip, "to", "any", "port", port, "proto", proto, "comment", COMMENT])
        log(f"ufw allow {ip} {port}/{proto}: {(result.stdout or result.stderr).strip()}")


def sync_rsyslog(allowed):
    wanted = rsyslog_conf(allowed)
    try:
        with open(RSYSLOG_CONF) as f:
            if f.read() == wanted:
                return
    except FileNotFoundError:
        pass
    backup = RSYSLOG_CONF + ".bak"
    if os.path.exists(RSYSLOG_CONF):
        shutil.copy2(RSYSLOG_CONF, backup)
    with open(RSYSLOG_CONF, "w") as f:
        f.write(wanted)
    check = run(["rsyslogd", "-N1"])
    if check.returncode != 0:
        log(f"rsyslog config rejected, old one restored: {(check.stderr or check.stdout).strip()[-300:]}")
        if os.path.exists(backup):
            shutil.copy2(backup, RSYSLOG_CONF)
        return
    restart = run(["systemctl", "restart", "rsyslog"])
    log(f"rsyslog now accepts {', '.join(allowed)}"
        + ("" if restart.returncode == 0 else f" (restart failed: {restart.stderr.strip()})"))


def main():
    url, token = os.environ.get("OPS_URL", "").strip(), os.environ.get("NH_TOKEN", "").strip()
    if not url.startswith("https://") or not token:
        log("OPS_URL (https://...) and NH_TOKEN must be set in /etc/jasiri/allow-sync.env")
        return 1
    static = [ip.strip() for ip in os.environ.get("STATIC_IPS", "").split(",") if ip.strip()]
    keep_days = int(os.environ.get("KEEP_DAYS", "30") or 30)
    try:
        seen = current_ips(fetch_sources(url, token))
    except Exception as e:                      # never change anything on a failed fetch
        log(f"couldn't ask OPS ({type(e).__name__}: {e}); nothing changed")
        return 0
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (FileNotFoundError, ValueError):
        state = {}
    state = next_state(state, seen, datetime.now(timezone.utc), keep_days)
    allowed = allowed_ips(state, static)
    if not allowed:
        log("no IP to allow yet (OPS has none current and STATIC_IPS is empty); nothing changed")
        return 0
    sync_ufw(allowed)
    sync_rsyslog(allowed)
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
