"""Hotspot Logins: the CCR2004's /ppp secrets, managed from Ops (owner's
call 2026-12-04, leaving FreeISPRadius; every login on that router is a
site). The router holds the logins and passwords; Ops reads them live
(db/ppp_router.py) and keeps only a change log (ppp_login_changes, migration
0049, never a password) and expiry dates (ppp_login_expiry, 0050).

Expiry: RouterOS has none for /ppp secrets, so expire_due() switches a login
off and disconnects it once its date passes (owner's choice), on the Hotspot
heartbeat's minute clock. A later date renews it and switches it back on.

A login is tied to a site by name: monitored_sites.pppoe_username, the same
username Hotspot Status watches. Renaming a login renames that too, so the
site's history carries on under the new name (see the 26 Nov ACK rename).
"""
import logging
import re
import threading
import time
from datetime import datetime, timezone

from psycopg2.extras import Json

from db import ppp_router as router
from db.connection import db_cursor, utc_iso

log = logging.getLogger(__name__)

ROUTER = router.ROUTER_NAME
NAME = re.compile(r"[A-Za-z0-9_.@-]{1,64}")
PASSWORD = re.compile(r"[!-~]{4,64}")           # printable, no spaces


def _utcnow():
    """Naive UTC, like every timestamp in the database."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


KEEP = object()                                  # update(): leave the expiry as it is
EXPIRE_EVERY_SECONDS = 60
_expire_lock = threading.Lock()
_last_expire_run = 0.0


class LoginError(ValueError):
    """Bad input, or a login that isn't there. str() is a plain sentence."""


def check_name(name):
    if not NAME.fullmatch(name or ""):
        raise LoginError("A login name is 1 to 64 letters, digits or _ . @ - (no spaces).")
    return name


def check_password(password):
    if not PASSWORD.fullmatch(password or ""):
        raise LoginError("A password is 4 to 64 characters, with no spaces.")
    return password


def _yes(value):
    return str(value).lower() in ("true", "yes")


# ---- The router's note: who the login is assigned to ----
# FreeISPRadius wrote "Name | Phone | Exp: 2027-02-12 23:59:00" on each
# login. Ops reads the name and phone and ignores the Exp part: the only
# expiry that counts is one set in Ops (owner's call, 4 Dec 2026). Ops writes
# the note back as "Name | Phone".

PHONE = re.compile(r"\+?[0-9][0-9 ]{3,19}")


def parse_note(comment):
    """{assigned_to, phone, other}. other: a note that isn't in the
    Name | Phone layout, shown as it is."""
    comment = (comment or "").strip()
    if "|" not in comment:
        return {"assigned_to": None, "phone": None, "other": comment or None}
    parts = [part.strip() for part in comment.split("|")]
    parts = [part for part in parts if part and not part.lower().startswith("exp")]
    phone = next((part for part in parts[1:] if PHONE.fullmatch(part)), None)
    rest = [part for part in parts[1:] if part != phone]
    return {"assigned_to": parts[0] if parts else None, "phone": phone, "other": " | ".join(rest) or None}


def note_text(assigned_to, phone):
    assigned_to, phone = (assigned_to or "").strip(), (phone or "").strip()
    if len(assigned_to) > 64 or "|" in assigned_to:
        raise LoginError("Assigned to is at most 64 characters, with no |.")
    if phone and not PHONE.fullmatch(phone):
        raise LoginError("A phone number is digits (and spaces), like 254722443237.")
    return " | ".join(part for part in (assigned_to, phone) if part)


# ---- Reading ----

def site_names():
    """pppoe_username -> {id, name} for the monitored sites that have one."""
    with db_cursor() as (_, cur):
        cur.execute("""SELECT ms.id, COALESCE(l.name, ms.name, 'VLAN ' || ms.vlan_id), ms.pppoe_username
                       FROM monitored_sites ms LEFT JOIN locations l ON l.id = ms.location_id
                       WHERE ms.pppoe_username IS NOT NULL AND ms.is_active""")
        return {username: {"id": site_id, "name": name} for site_id, name, username in cur.fetchall()}


def expiries():
    """login -> {expires_at, expired_at} (naive UTC) for logins with an expiry."""
    with db_cursor() as (_, cur):
        cur.execute("SELECT login, expires_at, expired_at FROM ppp_login_expiry WHERE router = %s", (ROUTER,))
        return {login: {"expires_at": at, "expired_at": done} for login, at, done in cur.fetchall()}


def merge(secrets, sessions, sites, expiry=None, now=None):
    """The page's rows from the router's secrets and active sessions, the
    sites and the expiry dates. Pure. on_radius: sessions online with no
    local secret (or that RouterOS says came through RADIUS). They stop
    working once RADIUS is switched off, so they need a local secret first."""
    expiry = expiry or {}
    now = now or _utcnow()
    by_name = {s["name"]: s for s in sessions if s.get("name")}
    logins = []
    for secret in sorted(secrets, key=lambda s: (s.get("name") or "").lower()):
        session = by_name.get(secret.get("name"))
        logins.append({
            "id": secret.get(".id"), "name": secret.get("name"), "profile": secret.get("profile"),
            "service": secret.get("service"), "disabled": _yes(secret.get("disabled")),
            "comment": secret.get("comment") or "",
            **{key: value for key, value in parse_note(secret.get("comment")).items()},
            "last_logged_out": secret.get("last-logged-out"), "last_caller_id": secret.get("last-caller-id"),
            "online": session is not None,
            "address": session.get("address") if session else None,
            "uptime": session.get("uptime") if session else None,
            "caller_id": session.get("caller-id") if session else None,
            "site": sites.get(secret.get("name")),
            "expires_at": utc_iso(expiry.get(secret.get("name"), {}).get("expires_at")),
            "expired": bool(expiry.get(secret.get("name")) and expiry[secret.get("name")]["expires_at"] <= now),
        })
    local = {s.get("name") for s in secrets}
    on_radius = [{"name": s["name"], "address": s.get("address"), "uptime": s.get("uptime"),
                  "site": sites.get(s["name"])}
                 for s in sorted(sessions, key=lambda s: (s.get("name") or "").lower())
                 if s.get("name") and (s["name"] not in local or _yes(s.get("radius")))]
    return logins, on_radius


def listing():
    logins, on_radius = merge(router.secrets(), router.active(), site_names(), expiries())
    return {"router": ROUTER, "logins": logins, "on_radius": on_radius, "profiles": router.profiles(),
            "changes": recent_changes()}


def recent_changes(login=None, limit=50):
    with db_cursor() as (_, cur):
        cur.execute(
            """SELECT c.at, c.login, c.action, c.details, u.name
               FROM ppp_login_changes c LEFT JOIN users u ON u.id = c.user_id
               WHERE c.router = %s AND (%s::text IS NULL OR c.login = %s)
               ORDER BY c.at DESC, c.id DESC LIMIT %s""",
            (ROUTER, login, login, limit))
        return [{"at": utc_iso(at), "login": name, "action": action, "details": details or {}, "by": by}
                for at, name, action, details, by in cur.fetchall()]


def password(secret_id, user_id):
    """One login's password, for the page's Show button. The view is logged."""
    secret = router.secret_password(secret_id)
    if secret is None:
        raise LoginError("That login isn't on the router any more. Refresh the list.")
    _log(user_id, secret["name"], "viewed_password")
    return {"name": secret["name"], "password": secret.get("password") or ""}


# ---- Changing ----

def create(user_id, name, password, profile, disabled=False, expires_at=None, assigned_to=None, phone=None):
    check_name(name)
    check_password(password)
    if not profile:
        raise LoginError("Pick a profile.")
    note = note_text(assigned_to, phone)
    if any(s.get("name") == name for s in router.secrets()):
        raise LoginError(f"There is already a login called {name}.")
    fields = {"name": name, "password": password, "profile": profile, "service": "pppoe",
              "disabled": "true" if disabled else "false"}
    if note:
        fields["comment"] = note
    router.create_secret(fields)
    details = {"profile": profile, "disabled": disabled}
    if note:
        details["assigned"] = note
    if expires_at is not None:
        _save_expiry(name, expires_at, user_id)
        details["expires_at"] = utc_iso(expires_at)
    _log(user_id, name, "created", details)
    return {"name": name}


def update(user_id, secret_id, name=None, password=None, profile=None, disabled=None, disconnect_now=False,
           expires_at=KEEP, now=None, assigned_to=KEEP, phone=KEEP):
    """Changes only what differs from the router's current values. Returns
    what changed. disconnect_now drops the live session so a new password
    or profile applies at once (the site reconnects within seconds).
    expires_at: a naive UTC datetime, None to take the expiry off, or KEEP.
    A later date on a login that expired renews it: it is switched back on."""
    now = now or _utcnow()
    current = next((s for s in router.secrets() if s.get(".id") == secret_id), None)
    if current is None:
        raise LoginError("That login isn't on the router any more. Refresh the list.")
    old_name = current["name"]
    fields, changes = {}, []
    if name is not None and name != old_name:
        check_name(name)
        if any(s.get("name") == name for s in router.secrets()):
            raise LoginError(f"There is already a login called {name}.")
        fields["name"] = name
        changes.append(("renamed", {"from": old_name, "to": name}))
    if password is not None:
        check_password(password)
        fields["password"] = password
        changes.append(("password", {}))
    if profile is not None and profile != current.get("profile"):
        fields["profile"] = profile
        changes.append(("profile", {"from": current.get("profile"), "to": profile}))
    if assigned_to is not KEEP or phone is not KEEP:
        now_note = parse_note(current.get("comment"))
        note = note_text(now_note["assigned_to"] if assigned_to is KEEP else assigned_to,
                         now_note["phone"] if phone is KEEP else phone)
        if note != (current.get("comment") or "").strip():
            fields["comment"] = note
            changes.append(("assigned", {"to": note}))
    old_expiry = expiries().get(old_name) if expires_at is not KEEP else None
    if expires_at is not KEEP:
        renewing = (old_expiry and old_expiry["expired_at"] and expires_at is not None and expires_at > now
                    and disabled is not True)
        if renewing:
            disabled = False                         # switched off by expiry: a later date switches it back on
        if (old_expiry or {}).get("expires_at") != expires_at:
            changes.append(("renewed" if renewing else "expiry", {"to": utc_iso(expires_at)}))
    if disabled is not None and disabled != _yes(current.get("disabled")):
        fields["disabled"] = "true" if disabled else "false"
        changes.append(("disabled" if disabled else "enabled", {}))
    if fields:
        router.update_secret(secret_id, fields)
    new_name = fields.get("name", old_name)
    if "name" in fields:
        followed = _rename_site(old_name, new_name)
        changes[0][1]["site_followed"] = followed
        _rename_expiry(old_name, new_name)
    if expires_at is not KEEP:
        if expires_at is None:
            _drop_expiry(new_name)
        elif (old_expiry or {}).get("expires_at") != expires_at:
            _save_expiry(new_name, expires_at, user_id)
    for action, details in changes:
        _log(user_id, new_name, action, details)
    if disconnect_now and _disconnect(user_id, (old_name, new_name)):
        changes.append(("disconnected", {}))
    return {"name": new_name, "changed": [action for action, _ in changes]}


def delete(user_id, secret_id):
    """Removes the login from the router for good (its session is dropped
    first, or it would stay connected). The site's monitoring is left as it
    is: Hotspot Status will show it down, which is the truth."""
    current = next((s for s in router.secrets() if s.get(".id") == secret_id), None)
    if current is None:
        raise LoginError("That login isn't on the router any more. Refresh the list.")
    name = current["name"]
    _disconnect(user_id, (name,))
    router.delete_secret(secret_id)
    _drop_expiry(name)
    _log(user_id, name, "deleted", {"profile": current.get("profile")})
    return {"name": name}


def disconnect(user_id, name):
    if not _disconnect(user_id, (name,)):
        raise LoginError(f"{name} isn't online.")
    return {"name": name}


def _disconnect(user_id, names):
    sessions = [s for s in router.active() if s.get("name") in names]
    for session in sessions:
        router.disconnect(session[".id"])
        _log(user_id, session["name"], "disconnected")
    return bool(sessions)


# ---- Expiry ----

def _save_expiry(name, expires_at, user_id):
    with db_cursor() as (conn, cur):
        cur.execute(
            """INSERT INTO ppp_login_expiry (router, login, expires_at, expired_at, set_by, set_at)
               VALUES (%s, %s, %s, NULL, %s, now())
               ON CONFLICT (router, login) DO UPDATE SET
                   expires_at = EXCLUDED.expires_at, expired_at = NULL,
                   set_by = EXCLUDED.set_by, set_at = now()""",
            (ROUTER, name, expires_at, user_id))
        conn.commit()


def _drop_expiry(name):
    with db_cursor() as (conn, cur):
        cur.execute("DELETE FROM ppp_login_expiry WHERE router = %s AND login = %s", (ROUTER, name))
        conn.commit()


def _rename_expiry(old_name, new_name):
    with db_cursor() as (conn, cur):
        cur.execute("UPDATE ppp_login_expiry SET login = %s WHERE router = %s AND login = %s",
                    (new_name, ROUTER, old_name))
        conn.commit()


def due(now):
    """Logins whose expiry has passed and that Ops hasn't switched off yet."""
    with db_cursor() as (_, cur):
        cur.execute("""SELECT login, expires_at FROM ppp_login_expiry
                       WHERE router = %s AND expired_at IS NULL AND expires_at <= %s ORDER BY expires_at""",
                    (ROUTER, now))
        return cur.fetchall()


def _mark_expired(name, now):
    with db_cursor() as (conn, cur):
        cur.execute("UPDATE ppp_login_expiry SET expired_at = %s WHERE router = %s AND login = %s",
                    (now, ROUTER, name))
        conn.commit()


def expire_due(now=None):
    """Switches off and disconnects every login whose expiry has passed.
    Returns the names. A router error stops the run; the next one retries."""
    now = now or _utcnow()
    rows = due(now)
    if not rows:
        return []
    secrets = {s.get("name"): s for s in router.secrets()}
    done = []
    for name, expires_at in rows:
        secret = secrets.get(name)
        if secret is not None and not _yes(secret.get("disabled")):
            router.update_secret(secret[".id"], {"disabled": "true"})
        if secret is not None:
            _disconnect(None, (name,))
        _mark_expired(name, now)
        _log(None, name, "expired", {"expires_at": utc_iso(expires_at), "found": secret is not None})
        done.append(name)
    return done


def expire_if_due():
    """The minute clock (called after each Hotspot heartbeat). At most once a
    minute, one at a time, only once the router is set up; never raises."""
    global _last_expire_run
    if not router.configured() or time.monotonic() - _last_expire_run < EXPIRE_EVERY_SECONDS:
        return
    if not _expire_lock.acquire(blocking=False):
        return
    try:
        _last_expire_run = time.monotonic()
        expired = expire_due()
        if expired:
            log.info("ppp logins: expired %s", ", ".join(expired))
    except Exception:
        log.exception("ppp logins: the expiry run failed; it tries again in a minute")
    finally:
        _expire_lock.release()


def _rename_site(old_name, new_name):
    """Hotspot Status follows the login's new name. True if a site had it.
    Never fails the rename (the router has it already): if another site
    already uses the new name, Manage sites has to sort that out by hand."""
    try:
        with db_cursor() as (conn, cur):
            cur.execute("UPDATE monitored_sites SET pppoe_username = %s WHERE pppoe_username = %s",
                        (new_name, old_name))
            conn.commit()
            return cur.rowcount > 0
    except Exception:
        log.exception("ppp logins: the site watching %s couldn't follow the rename to %s", old_name, new_name)
        return False


def _log(user_id, login, action, details=None):
    """Never fails the change itself: the router already has it."""
    assert "password" not in (details or {}), "a password never goes in the change log"
    try:
        with db_cursor() as (conn, cur):
            cur.execute("INSERT INTO ppp_login_changes (user_id, router, login, action, details) VALUES (%s, %s, %s, %s, %s)",
                        (user_id, ROUTER, login, action, Json(details or {})))
            conn.commit()
    except Exception:
        log.exception("ppp logins: couldn't log %s on %s (the router has the change)", action, login)
