# PPPoE logins from Ops: router setup

Hotspot Sites → PPPoE logins reads and changes the CCR2004's `/ppp secret`
list through RouterOS's REST API (owner's call, 4 Dec 2026, leaving
FreeISPRadius). Ops only ever calls `/ppp/secret`, `/ppp/active` and
`/ppp/profile` (`db/ppp_router.py` refuses anything else), but the router
login it holds can do more than that: RouterOS can't limit a login to `/ppp`.
That is why it is locked down three ways below:
- it is a user of its own;
- it is reachable only from Render's addresses;
- the router's certificate is pinned in Ops.

How Ops reaches the CCR2004: it has no working public address of its own
(its MPAPS route is inactive; its default route is the CCR2116 at
192.168.99.1). So the CCR2116 forwards one port of its public IP to the
CCR2004 at 192.168.99.3, for Render's addresses only.

Each step says **where** to type it. Paste one line at a time.

## 0. What you need first

- **Render's outbound addresses:** Render dashboard → the Ops service →
  Connect → Outbound. Write them down; below they are `RENDER_IPS`
  (comma-separated, e.g. `74.220.48.0/24,74.220.56.0/24`).
- **The port:** `8443` below. On 4 Dec www-ssl was off with no certificate,
  and 443 belonged to `reverse-proxy`, so 8443 disturbs nothing.
- While FreeISPRadius is still connected, it reaches this router through the
  `api` service (8728, from 10.8.0.1 over the `freeispradius` tunnel) and can
  change PPPoE logins too. When the move is done: `/ip service disable api`.

## 1. CCR2004: back up

**Where:** CCR2004, Winbox → New Terminal.
```
/export file=before-ops-ppp
```

## 2. CCR2004: the certificate

**Where:** CCR2004 terminal.
```
/certificate add name=ops-api common-name=ccr2004-ops days-valid=3650 key-usage=digital-signature,key-encipherment,tls-server
```
A small certificate authority to sign it with (RouterOS 7.24 refuses to
self-sign a server-only certificate: "CA not found"):
```
/certificate add name=ops-ca common-name=ccr2004-ops-ca days-valid=3650 key-usage=key-cert-sign,crl-sign
```
```
/certificate sign ops-ca
```
```
/certificate sign ops-api ca=ops-ca
```
Wait about 10 seconds, then:
```
/certificate print detail where name=ops-api
```
Copy the `fingerprint=` value (64 letters and digits). That is
`PPP_ROUTER_CERT_SHA256` in step 6.

## 3. CCR2004: the HTTPS service

**Where:** CCR2004 terminal. `address=` limits who can even open the
connection to Render's addresses.
```
/ip service set www-ssl certificate=ops-api port=8443 address=RENDER_IPS disabled=no
```

## 4. CCR2004: Ops's own user

**Where:** CCR2004 terminal. The group allows the REST API, reading and
writing, and seeing passwords (`sensitive`); no Winbox, SSH, reboot or
user changes.
```
/user group add name=ops-ppp policy=read,write,rest-api,sensitive comment="Ops: PPPoE logins only (by Ops's code)"
```
Make a long random password (40+ characters) and keep it for step 6:
```
/user add name=ops-ppp group=ops-ppp address=RENDER_IPS password="THE_LONG_PASSWORD" comment="Ops PPPoE logins"
```

## 5. CCR2116: forward the port

**Where:** CCR2116 terminal. One line per Render address:
```
/ip firewall address-list add list=render-outbound address=ONE_RENDER_IP comment="Ops (Render) outbound"
```
Then the forward. The outside port is **18443**: 8443 from the internet
already goes to the NetFlow console (NAT rule "public NetFlow console", above
this one), which is what kept Ops out on the first try (4 Dec):
```
/ip firewall nat add chain=dstnat dst-address=102.204.196.154 protocol=tcp dst-port=18443 src-address-list=render-outbound action=dst-nat to-addresses=192.168.99.3 to-ports=8443 comment="Ops -> CCR2004 PPPoE REST"
```
`102.204.196.154` is the CCR2116's MPAPS address. After a provider change,
this rule and `PPP_ROUTER_URL` need the new address.

## 6. Render: the settings

**Where:** Render dashboard → Ops service → Environment.

| Key | Value |
|---|---|
| `PPP_ROUTER_URL` | `https://102.204.196.154:18443` |
| `PPP_ROUTER_USER` | `ops-ppp` |
| `PPP_ROUTER_PASSWORD` | the password from step 4 |
| `PPP_ROUTER_CERT_SHA256` | the fingerprint from step 2 |

Save; Render restarts Ops. Open Hotspot Sites: the PPPoE logins list should
load. Give the right roles Roles → Sites → Manage PPPoE Logins.

## Roll back

- **CCR2004:**
  - `/ip service set www-ssl disabled=yes`
  - `/certificate remove ops-api,ops-ca`
  - `/user remove ops-ppp`
  - `/user group remove ops-ppp`
- **CCR2116:**
  - `/ip firewall nat remove [find comment="Ops -> CCR2004 PPPoE REST"]`
- **Render:** delete the four `PPP_ROUTER_*` keys. The panel then says it
  isn't connected; nothing else in Ops changes.
