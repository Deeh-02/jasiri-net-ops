"""Following the uplink (pure; no database).

The CCR2116's internet link is whichever default route it is using. The
Network page's 15-second heartbeat keeps that in network_uplinks (port,
gateway, the route's comment as its name, the admin's capacity), so Network
Health doesn't need anyone to tell it about a provider change (2026-12-03:
the Airtel -> MPAPS switch took eight manual fixes):

  - the port changes at once (uplink_port): the router's LINK counters come
    from another port from then on, so a reading either side of the change
    isn't compared with the one before it;
  - a different link (port or gateway) that stays the uplink for
    PROVIDER_SWITCH_SETTLE_MINUTES is a provider switch (uplink_link):
    "provider switched at" becomes the moment it took over, and the capacity
    that link's admin figure. A shorter failover isn't: going back to the
    known link just forgets it (uplink_candidate).

follow() returns the nh_settings values to write ({} = nothing changed).
"""
from datetime import datetime, timedelta

from network_health import config


def provider_name(label, interface=None):
    """The provider's name from the route's comment: "airtel Primary" ->
    "airtel", "MPAPS ROUTE" -> "MPAPS". Falls back to the port."""
    words = [w for w in (label or "").split() if w.lower() not in config.UPLINK_LABEL_NOISE]
    return " ".join(words) or (label or "").strip() or interface or None


def identity(current):
    """What identifies a link: its port and gateway (and its name, shown)."""
    return {"interface": current["interface"], "gateway": current.get("gateway"), "label": current.get("label")}


def same_link(a, b):
    return bool(a and b) and a.get("interface") == b.get("interface") and a.get("gateway") == b.get("gateway")


def _moment(text):
    try:
        return datetime.fromisoformat(text) if text else None
    except (TypeError, ValueError):
        return None


def follow(known, candidate, port, current, now, settle_minutes=None):
    """known: the link NH judges against ({interface, gateway, label}, None
    until first seen). candidate: a different link waiting to settle
    ({..., since}). port: {interface, since} of the last port seen. current:
    the heartbeat's active link ({interface, gateway, label, capacity_mbps,
    capacity_source}). Returns {setting key: new value}."""
    settle = timedelta(minutes=config.PROVIDER_SWITCH_SETTLE_MINUTES if settle_minutes is None else settle_minutes)
    writes = {}
    if port is None:
        writes["uplink_port"] = {"interface": current["interface"], "since": None}    # first sight: no change to skip
    elif port.get("interface") != current["interface"]:
        writes["uplink_port"] = {"interface": current["interface"], "since": now.isoformat()}
    ident = identity(current)
    if known is None:
        writes["uplink_link"] = ident
        if candidate:
            writes["uplink_candidate"] = None
        return writes
    if same_link(known, current):
        if known.get("label") != ident["label"]:
            writes["uplink_link"] = ident             # renamed on the router: same link
        if candidate:
            writes["uplink_candidate"] = None         # a failover that ended before it settled
        return writes
    if not same_link(candidate, current):
        writes["uplink_candidate"] = {**ident, "since": now.isoformat()}
        return writes
    since = _moment(candidate.get("since")) or now
    if now - since < settle:
        return writes
    writes["uplink_link"] = ident
    writes["uplink_candidate"] = None
    writes["provider_switched_at"] = since.isoformat()
    if current.get("capacity_source") == "admin" and current.get("capacity_mbps"):
        writes["uplink_capacity_mbps"] = str(float(current["capacity_mbps"]))
    return writes


def port_changed_between(port, earlier, later, margin_minutes=None):
    """Did the uplink's port change between two LINK readings (with a margin:
    the change is seen up to a heartbeat after it happens)?"""
    since = _moment((port or {}).get("since"))
    if since is None or earlier is None or later is None:
        return False
    margin = timedelta(minutes=config.UPLINK_PORT_CHANGE_MARGIN_MINUTES if margin_minutes is None else margin_minutes)
    return earlier < since <= later + margin
