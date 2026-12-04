"""Hotspot Sites > PPPoE logins: the CCR2004's /ppp secrets, managed from Ops
(owner's call 2026-12-04, leaving FreeISPRadius; every login on that router
is a site). The router holds the logins and passwords; Ops reads them live
(db/ppp_router.py) and only keeps a change log (ppp_login_changes, migration
0049), which never holds a password.

A login is tied to a site by name: monitored_sites.pppoe_username, the same
username Hotspot Status watches. Renaming a login renames that too, so the
site's history carries on under the new name (see the 26 Nov ACK rename).
"""
import logging
import re

from psycopg2.extras import Json

from db import ppp_router as router
from db.connection import db_cursor, utc_iso

log = logging.getLogger(__name__)

ROUTER = router.ROUTER_NAME
NAME = re.compile(r"[A-Za-z0-9_.@-]{1,64}")
PASSWORD = re.compile(r"[!-~]{4,64}")           # printable, no spaces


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


# ---- Reading ----

def site_names():
    """pppoe_username -> {id, name} for the monitored sites that have one."""
    with db_cursor() as (_, cur):
        cur.execute("""SELECT ms.id, COALESCE(l.name, ms.name, 'VLAN ' || ms.vlan_id), ms.pppoe_username
                       FROM monitored_sites ms LEFT JOIN locations l ON l.id = ms.location_id
                       WHERE ms.pppoe_username IS NOT NULL AND ms.is_active""")
        return {username: {"id": site_id, "name": name} for site_id, name, username in cur.fetchall()}


def merge(secrets, sessions, sites):
    """The page's rows from the router's secrets and active sessions and the
    sites. Pure. on_radius: sessions online with no local secret (or that
    RouterOS says came through RADIUS). They stop working once RADIUS is
    switched off, so they need a local secret first."""
    by_name = {s["name"]: s for s in sessions if s.get("name")}
    logins = []
    for secret in sorted(secrets, key=lambda s: (s.get("name") or "").lower()):
        session = by_name.get(secret.get("name"))
        logins.append({
            "id": secret.get(".id"), "name": secret.get("name"), "profile": secret.get("profile"),
            "service": secret.get("service"), "disabled": _yes(secret.get("disabled")),
            "comment": secret.get("comment") or "",
            "last_logged_out": secret.get("last-logged-out"), "last_caller_id": secret.get("last-caller-id"),
            "online": session is not None,
            "address": session.get("address") if session else None,
            "uptime": session.get("uptime") if session else None,
            "site": sites.get(secret.get("name")),
        })
    local = {s.get("name") for s in secrets}
    on_radius = [{"name": s["name"], "address": s.get("address"), "uptime": s.get("uptime"),
                  "site": sites.get(s["name"])}
                 for s in sorted(sessions, key=lambda s: (s.get("name") or "").lower())
                 if s.get("name") and (s["name"] not in local or _yes(s.get("radius")))]
    return logins, on_radius


def listing():
    logins, on_radius = merge(router.secrets(), router.active(), site_names())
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

def create(user_id, name, password, profile, disabled=False):
    check_name(name)
    check_password(password)
    if not profile:
        raise LoginError("Pick a profile.")
    if any(s.get("name") == name for s in router.secrets()):
        raise LoginError(f"There is already a login called {name}.")
    router.create_secret({"name": name, "password": password, "profile": profile, "service": "pppoe",
                          "disabled": "true" if disabled else "false"})
    _log(user_id, name, "created", {"profile": profile, "disabled": disabled})
    return {"name": name}


def update(user_id, secret_id, name=None, password=None, profile=None, disabled=None, disconnect_now=False):
    """Changes only what differs from the router's current values. Returns
    what changed. disconnect_now drops the live session so a new password
    or profile applies at once (the site reconnects within seconds)."""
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
    if disabled is not None and disabled != _yes(current.get("disabled")):
        fields["disabled"] = "true" if disabled else "false"
        changes.append(("disabled" if disabled else "enabled", {}))
    if fields:
        router.update_secret(secret_id, fields)
    new_name = fields.get("name", old_name)
    if "name" in fields:
        followed = _rename_site(old_name, new_name)
        changes[0][1]["site_followed"] = followed
    for action, details in changes:
        _log(user_id, new_name, action, details)
    if disconnect_now and _disconnect(user_id, (old_name, new_name)):
        changes.append(("disconnected", {}))
    return {"name": new_name, "changed": [action for action, _ in changes]}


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
