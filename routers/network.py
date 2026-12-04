"""Network page (CCR2116): the router's ingest endpoint and the page's reads.

INGEST is token-auth, not JWT, for the same reason as /monitoring/ingest (a
RouterOS script can't hold a JWT — see ARCHITECTURE.md "Monitoring ingest
auth"). One token per router, from NETWORK_INGEST_TOKEN_<SLUG> (e.g.
NETWORK_INGEST_TOKEN_CCR2116), sent as "Authorization: Bearer <token>". It
can only post readings. Unlike /monitoring/ingest, bad data is answered with
a 4xx (this feature's scope asks for that); every rejection is logged with
its reason so a broken script is still visible from the Render log.

READS need Sites > Network on the role (sites:view_network; admins always).
Nothing here returns phone numbers, payment amounts or PPP passwords — the
router script never reads /ppp secret at all.
"""
import hmac
import ipaddress
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from db import network as db
from db import onu_alerts, smartolt
# The only link between the two features, at the owner's request
# (2026-11-20): this heartbeat is Network Health's second clock. Deleting
# this import and the tick() line below removes it; nothing else here
# knows Network Health exists.
from network_health.service import tick as network_health_tick
from routers.auth import get_current_user
from routers.permissions import require_admin, user_has_permission

router = APIRouter()
log = logging.getLogger(__name__)

MAX_BODY_BYTES = 128 * 1024          # RouterOS can't send more than 64 KB anyway
INGEST_LIMIT_PER_MINUTE = 60         # live every 15 s + a few session parts a minute
SLUG = re.compile(r"^[a-z0-9-]{1,32}$")


# ---- Message shapes ----

def _number_or_none(value):
    """SFP and health readings arrive as numbers on some RouterOS builds and
    as text like "-6.123dBm" or "45C" on others; keep the number."""
    if value is None or isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        match = re.match(r"\s*(-?\d+(?:\.\d+)?)", value)
        return float(match.group(1)) if match else None
    raise ValueError("expected a number")


def _dbm(value):
    """Optical power in dBm. This RouterOS (7.24.2 on the CCR2116) hands scripts
    thousandths of a dBm (-6291 for -6.291 dBm); other builds give -6.291
    or "-6.291dBm". No real SFP reads beyond +-100 dBm, so anything that large
    is thousandths."""
    number = _number_or_none(value)
    if number is not None and abs(number) >= 100:
        return round(number / 1000, 3)
    return number


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Sfp(Strict):
    temp_c: Optional[float] = None
    rx_dbm: Optional[float] = None
    tx_dbm: Optional[float] = None

    _temp = field_validator("temp_c", mode="before")(_number_or_none)
    _power = field_validator("rx_dbm", "tx_dbm", mode="before")(_dbm)


class Uplink(Strict):
    interface: str = Field(max_length=64)
    running: bool
    link_rate: Optional[str] = Field(default=None, max_length=32)
    rx_bps: int = Field(ge=0, le=100_000_000_000)
    tx_bps: int = Field(ge=0, le=100_000_000_000)
    rx_errors: Optional[int] = Field(default=None, ge=0)
    tx_errors: Optional[int] = Field(default=None, ge=0)
    rx_drops: Optional[int] = Field(default=None, ge=0)
    tx_drops: Optional[int] = Field(default=None, ge=0)
    sfp: Optional[Sfp] = None


class Gateway(Strict):
    address: Optional[str] = Field(default=None, max_length=64)
    source: Literal["auto", "config", "none"]
    alive: Optional[bool] = None
    loss_pct: Optional[float] = Field(default=None, ge=0, le=100)
    rtt_ms_avg: Optional[float] = Field(default=None, ge=0)
    rtt_ms_max: Optional[float] = Field(default=None, ge=0)
    arp: Optional[str] = Field(default=None, max_length=32)


class Link(Uplink):
    """One internet link: the uplink's readings plus what the router knows
    about its route. `label` is the route's comment ("airtel Primary"), `active`
    whether that route is the one carrying traffic, `distance` its priority
    (lowest = the link the owner prefers)."""
    label: Optional[str] = Field(default=None, max_length=64)
    active: Optional[bool] = None
    distance: Optional[int] = Field(default=None, ge=0, le=255)
    gateway: Optional[Gateway] = None


class Internet(Strict):
    target: str = Field(max_length=64)
    alive: Optional[bool] = None
    loss_pct: Optional[float] = Field(default=None, ge=0, le=100)
    rtt_ms_avg: Optional[float] = Field(default=None, ge=0)


class System(Strict):
    cpu_pct: Optional[float] = Field(default=None, ge=0, le=100)
    mem_used_pct: Optional[float] = Field(default=None, ge=0, le=100)
    temp_c: Optional[float] = None
    routeros: Optional[str] = Field(default=None, max_length=40)

    _numbers = field_validator("temp_c", mode="before")(_number_or_none)


class RouterEvent(Strict):
    event_id: str = Field(min_length=1, max_length=64)
    type: Literal["gateway_down"]
    duration_s: int = Field(ge=0, le=90 * 86400)
    ended_ago_s: int = Field(ge=0, le=90 * 86400)


class LiveMessage(Strict):
    router: str
    seq: Optional[int] = Field(default=None, ge=0)
    uptime_s: int = Field(ge=0)
    # The router sends `links` (one per default route). Scripts written before
    # that sent a single `uplink` + `gateway`; those are wrapped as one link.
    links: Optional[list[Link]] = Field(default=None, min_length=1, max_length=8)
    uplink: Optional[Uplink] = None
    gateway: Optional[Gateway] = None
    internet: Optional[Internet] = None
    system: System
    pppoe_online: int = Field(ge=0, le=100_000)
    events: list[RouterEvent] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _one_shape(self):
        if self.links is None:
            if self.uplink is None or self.gateway is None:
                raise ValueError("send `links`, or both `uplink` and `gateway`")
            self.links = [Link(**self.uplink.model_dump(), active=True, gateway=self.gateway)]
        elif self.uplink is not None or self.gateway is not None:
            raise ValueError("send either `links` or `uplink` + `gateway`, not both")
        names = [link.interface for link in self.links]
        if len(set(names)) != len(names):
            raise ValueError("the same interface appears twice in `links`")
        self.uplink = self.gateway = None   # from here on, `links` is the one source
        return self


class Session(Strict):
    name: str = Field(min_length=1, max_length=128)
    address: Optional[str] = Field(default=None, max_length=45)
    caller_id: Optional[str] = Field(default=None, max_length=64)
    uptime_s: Optional[int] = Field(default=None, ge=0)
    service: Optional[str] = Field(default=None, max_length=32)
    session_id: Optional[str] = Field(default=None, max_length=64)


class SessionsMessage(Strict):
    router: str
    batch_id: str = Field(min_length=1, max_length=40)
    part: int = Field(ge=1, le=200)
    parts: int = Field(ge=1, le=200)
    rows: list[Session] = Field(max_length=200)


# ---- Ingest ----

_recent_posts = defaultdict(deque)
_rate_lock = threading.Lock()


def _check_rate(slug):
    now = time.monotonic()
    with _rate_lock:
        times = _recent_posts[slug]
        while times and now - times[0] >= 60:
            times.popleft()
        if len(times) >= INGEST_LIMIT_PER_MINUTE:
            raise HTTPException(status_code=429, detail="Too many readings from this router")
        times.append(now)


# One live reading per router at a time. The database already stores them
# one by one (record_live locks the router's row); this lock is about
# threads. If a reading is still being stored when the next one arrives 15 s
# later, the database is slow, so the new one is skipped instead of queueing
# another thread behind it. Session-list parts are never skipped: a missing
# part would leave the list incomplete.
_live_locks = defaultdict(threading.Lock)


def _live_lock(slug):
    with _rate_lock:
        return _live_locks[slug]


def _reject(status, reason, slug=None):
    log.warning("network ingest rejected (%s): %s router=%s", status, reason, slug)
    raise HTTPException(status_code=status, detail=reason)


def check_token(authorization, slug):
    """True if `authorization` is 'Bearer <this router's token>'. Constant-time.
    A router with no token configured accepts nothing (fails closed)."""
    # strip(): a dashboard paste often adds a trailing space or newline, which
    # would otherwise make a correct token silently never match.
    expected = (os.environ.get(f"NETWORK_INGEST_TOKEN_{slug.upper().replace('-', '_')}") or "").strip()
    if not expected or not authorization or not authorization.startswith("Bearer "):
        return False
    return hmac.compare_digest(authorization[len("Bearer "):].encode(), expected.encode())


def public_ip(request):
    """The caller's public IP: the first public address in X-Forwarded-For
    (Render's proxy puts the client there), else the socket's peer. Only
    ever stored for a request whose token has already been checked."""
    candidates = [part.strip() for part in (request.headers.get("x-forwarded-for") or "").split(",")]
    candidates.append(request.client.host if request.client else "")
    for candidate in candidates:
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address.is_global:
            return str(address)
    return None


def parse_message(data):
    """LiveMessage or SessionsMessage, or raises ValueError/ValidationError."""
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    if "links" in data or "uplink" in data:
        return LiveMessage.model_validate(data)
    if "batch_id" in data:
        return SessionsMessage.model_validate(data)
    raise ValueError("neither a live message (links) nor a session list (batch_id)")


@router.post("/network/ingest")
async def ingest(request: Request):
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        _reject(413, "payload too large")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        _reject(413, "payload too large")
    try:
        data = json.loads(body)
    except ValueError:
        _reject(400, "body is not valid JSON")
    slug = data.get("router") if isinstance(data, dict) else None
    if not isinstance(slug, str) or not SLUG.match(slug):
        _reject(401, "missing or invalid router")
    # Token before anything else about the router, so an unauthenticated
    # caller learns nothing about which routers exist.
    if not check_token(request.headers.get("authorization"), slug):
        # Lengths only, never the values: tells "variable missing" (0) from
        # "set but different" when a token is rejected.
        configured = len((os.environ.get(f"NETWORK_INGEST_TOKEN_{slug.upper().replace('-', '_')}") or "").strip())
        sent = len((request.headers.get("authorization") or "").removeprefix("Bearer ").strip())
        log.warning("network ingest token mismatch router=%s configured_len=%s sent_len=%s", slug, configured, sent)
        _reject(401, "invalid ingest token", slug)
    return await run_in_threadpool(_store, slug, data, public_ip(request))


def _store(slug, data, from_ip):
    """Everything ingest does with the database, after the token is checked.
    Runs in a worker thread: called from the async route directly, a slow
    query would stop the whole app until it finished (2026-12-04 outage).
    The live lock is taken and released here, in the thread doing the work,
    so a caller that hangs up can't free it while the write is still going."""
    if not ("links" in data or "uplink" in data):     # parse_message's test for a live reading
        return _store_message(slug, data, from_ip)
    lock = _live_lock(slug)
    if not lock.acquire(blocking=False):
        log.warning("network ingest: router=%s's previous reading is still being stored; this one is skipped", slug)
        return {"ok": True, "skipped": "the previous reading is still being stored"}
    try:
        return _store_message(slug, data, from_ip)
    finally:
        lock.release()


def _store_message(slug, data, from_ip):
    known = db.get_router(slug)
    if known is None or not known["is_enabled"]:
        _reject(403, "unknown or disabled router", slug)
    _check_rate(slug)
    try:
        message = parse_message(data)
    except ValidationError as e:
        _reject(422, f"invalid message: {e.errors()[0]['loc']} {e.errors()[0]['msg']}", slug)
    except ValueError as e:
        _reject(422, str(e), slug)
    if isinstance(message, LiveMessage):
        # The router's public IP rides along with the reading: Network
        # Health hands it to the Frankfurt server, whose firewall and syslog
        # filter must follow a provider change (2026-12-03).
        result = db.record_live(slug, {**message.model_dump(), "from_ip": from_ip})
        # The heartbeat is also the SmartOLT poller's clock (Phase 6A). It
        # only starts a thread when a poll is due, and never raises.
        smartolt.poll_if_due()
        onu_alerts.tick()              # LOS alerts' reminder clock (at most once a minute)
        network_health_tick()          # Network Health's silence checks (at most once a minute)
        return {"ok": True, **result}
    if message.part > message.parts:
        _reject(422, "part is larger than parts", slug)
    return {"ok": True, **db.record_session_part(slug, message.model_dump())}


# ---- Reads ----

def require_network_view(current_user: dict = Depends(get_current_user)):
    if not user_has_permission(current_user, "sites", "view_network"):
        raise HTTPException(status_code=403, detail="You don't have permission to view the network page")
    return current_user


def _found(result):
    if result is None:
        raise HTTPException(status_code=404, detail="Unknown router")
    return result


@router.get("/network/overview")
def network_overview(router: str = "ccr2116", current_user: dict = Depends(require_network_view)):
    data = _found(db.overview(router))
    # Only an admin may correct a link's capacity (see PUT /network/uplinks/capacity).
    return {**data, "can_edit_capacity": current_user["role"] == "admin"}


class CapacityRequest(Strict):
    router: str = Field(default="ccr2116", max_length=32)
    interface: str = Field(min_length=1, max_length=64)
    # None puts the link back on its automatic figure (the port speed).
    capacity_mbps: Optional[float] = Field(default=None, gt=0, le=100_000)


@router.put("/network/uplinks/capacity")
def set_uplink_capacity(body: CapacityRequest, current_user: dict = Depends(require_admin)):
    result = db.set_capacity(body.router, body.interface, body.capacity_mbps)
    if result is None:
        raise HTTPException(status_code=404, detail="No such link on that router")
    log.info("network capacity set by %s: router=%s link=%s capacity=%s", current_user.get("username"),
             body.router, body.interface, body.capacity_mbps)
    return {"ok": True, **result}


class ServiceRequest(Strict):
    router: str = Field(default="ccr2116", max_length=32)
    interface: str = Field(min_length=1, max_length=64)
    in_service: bool


@router.put("/network/uplinks/service")
def set_uplink_service(body: ServiceRequest, current_user: dict = Depends(require_admin)):
    """Switch a link off (plugged in but not paid for / not in use) or back on.
    An off link stays on the page, greyed, but raises no warnings or events."""
    result = db.set_in_service(body.router, body.interface, body.in_service)
    if result is None:
        raise HTTPException(status_code=404, detail="No such link on that router")
    log.info("network link service changed by %s: router=%s link=%s in_service=%s", current_user.get("username"),
             body.router, body.interface, body.in_service)
    return {"ok": True, **result}


@router.get("/network/pppoe")
def network_pppoe(router: str = "ccr2116", current_user: dict = Depends(require_network_view)):
    return _found(db.pppoe(router))


@router.get("/network/uplink-history")
def network_uplink_history(router: str = "ccr2116", range: str = "1h", link: Optional[str] = None,
                           current_user: dict = Depends(require_network_view)):
    if db.get_router(router) is None:
        raise HTTPException(status_code=404, detail="Unknown router")
    if link is not None and len(link) > 64:
        raise HTTPException(status_code=400, detail="link is too long")
    try:
        return db.uplink_history(router, range, link=link)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/network/events")
def network_events(router: str = "ccr2116", limit: int = 50, current_user: dict = Depends(require_network_view)):
    if db.get_router(router) is None:
        raise HTTPException(status_code=404, detail="Unknown router")
    return {"events": db.events(router, limit=max(1, min(limit, 100)))}
