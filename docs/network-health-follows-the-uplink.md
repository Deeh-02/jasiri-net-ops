# Network Health follows the uplink

After the switch from Airtel to MPAPS (1 Dec 2026), Network Health was blind
for 27 hours. Bringing it back took eight manual fixes in three places. This
change makes the next provider change, or a long failover to a backup link,
need none of them.

| What | Followed by | Install |
|---|---|---|
| Which port is the uplink, and which gateway `p-gw` pings | The router's NH scripts (`router/nh/`), from the active default route | Once, on the CCR2116 |
| "Provider switched at" and the uplink capacity | OPS: a new link that holds for 60 minutes is a switch; capacity comes from the Network page's admin figure | Nothing (deploy) |
| Labels: "Uplink traffic (port)", "MPAPS gateway", "Download (from MPAPS)" | OPS, from the route's comment | Nothing (deploy) |
| A port change looking like thousands of link drops | OPS skips comparing counters across a port change | Nothing (deploy) |
| Frankfurt's firewall (ufw) and rsyslog filter | `jasiri-allow-sync` on Frankfurt, from the IP the routers' heartbeat arrives from | Once, on Frankfurt |
| A customer probe that stops reporting | OPS: "Customer probe offline" after 30 min; its old loss/slow alerts close | Nothing (deploy) |

Deploy OPS first: the Frankfurt sync asks OPS for the IP
(`GET /network/health/sources`).

## 1. The router scripts (CCR2116)

Back up first, in the terminal:

```
/system script export file=nh-scripts-before-follow
```

Then, for each of `probe-log`, `link-log` and `speed-log`, go to Winbox → System →
Scripts, double-click the script, replace **Source** with the file of the same name
in `router/nh/`, and click OK. The schedulers stay as they are.

Check within a minute: `/log print where message~"PROBE"` shows a new line with
`down_mbps` matching the traffic, and `/tool netwatch print where comment="p-gw"`
shows the active route's gateway.

To roll back, `/import nh-scripts-before-follow.rsc` restores the old sources.

## 2. Frankfurt: `jasiri-allow-sync`

The script is `tools/frankfurt/jasiri_allow_sync.py`, with a systemd service and
timer next to it. Every minute it:
- asks OPS for the routers' public IP (using the shipper's token);
- remembers each IP for 30 days;
- adds any missing ufw rules (514/udp, 5201/tcp+udp, 80/tcp), commented `jasiri-sync`;
- rewrites `/etc/rsyslog.d/10-jasiri.conf`, but only when the list changes. If
  `rsyslogd -N1` rejects the new file, it restores the old one.

It never removes a rule that was added by hand. It changes nothing if OPS can't be reached.

From the computer with the repo (WSL):

```
scp tools/frankfurt/jasiri_allow_sync.py tools/frankfurt/jasiri-allow-sync.service tools/frankfurt/jasiri-allow-sync.timer root@195.238.122.164:/root/
```

On Frankfurt, as root:

```
install -m 755 /root/jasiri_allow_sync.py /usr/local/bin/jasiri-allow-sync
install -m 644 /root/jasiri-allow-sync.service /root/jasiri-allow-sync.timer /etc/systemd/system/
mkdir -p /etc/jasiri
nano /etc/jasiri/allow-sync.env
chmod 600 /etc/jasiri/allow-sync.env
systemctl daemon-reload
systemctl start jasiri-allow-sync.service
journalctl -u jasiri-allow-sync -n 20 --no-pager
systemctl enable --now jasiri-allow-sync.timer
```

`/etc/jasiri/allow-sync.env` holds:

```
OPS_URL=https://<the OPS app>.onrender.com
NH_TOKEN=<the shipper's NETWORK_HEALTH_TOKEN>
STATIC_IPS=102.0.27.188
```

`STATIC_IPS` lists addresses that are always allowed, such as a backup link's
fixed IP. The shipper's token is in the shipper's own settings; `systemctl cat
jasiri-shipper` shows where they are.

The first run rewrites the rsyslog file with a "Managed by" header and restarts
rsyslog once. After that it is quiet unless the IP changes.
