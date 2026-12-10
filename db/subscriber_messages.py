"""Hotspot subscriber messages: automatic SMS to hotspot customers (owner's
call 2026-12-07). Set up under System > Configs > SMS Templates > Hotspot subscribers,
logged under Reports > SMS Status > Hotspot subscribers. Migration 0051.

  activated  a pass was bought: which pass and until when. M-Pesa and the
             bank already confirm the money; this confirms the PASS.
  ending     the pass is nearly used up: at a set % of its length
  ended      the pass ran out and wasn't renewed, some minutes after

Every message is off until someone switches it on, and goes at most once per
purchase (the unique index on subscriber_messages, claimed before sending).

Where the facts come from: revenue_events, one row per purchase, written
from the router's hotspot user list every 5 minutes (db/monitoring.py
_record_revenue). The phone number is the front of the username
(254716855331-1:FA); the pass ends at the user's Exp:.

Exp: is Nairobi time. Measured 2026-12-07 over a week of purchases (6,057):
expiry minus the moment Ops first saw the purchase came to the package's
length plus 3 hours for every package (24hr pass: 27 h; Quick Surf, a 2 h
pass: 5 h). So the pass ends at expiry_seen - 3 h in UTC, the zone every
other timestamp here is in.

run_if_due() runs after each Hotspot heartbeat: at most once a minute, one
run at a time, and it never raises, so a slow SMS provider can't stall the
heartbeat. A message that would go out more than LATE_WINDOW after its time
(Ops was down, or the message was only just switched on) is skipped, not
sent late: nobody wants "your pass ends in 12 min" an hour after it ended.
"""
import logging
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta

from psycopg2.extras import Json

from db import alert_channels
from db.alert_templates import PLACEHOLDER_RE, render
from db.connection import EAT, db_cursor, utc_iso

log = logging.getLogger(__name__)

EXPIRY_TO_UTC = timedelta(hours=3)        # Exp: is Nairobi time (see the top)
RUN_EVERY_SECONDS = 60
MAX_PER_RUN = 60                          # the rest go next minute
ACTIVATED_WINDOW = timedelta(minutes=30)  # a purchase older than this gets no "activated"
LATE_WINDOW = timedelta(minutes=15)       # a reminder later than this is skipped
LONGEST_PASS = timedelta(days=32)
MAX_LENGTH = 480
TODAY_STATUSES = ("sent", "failed", "skipped_quiet_hours", "skipped_no_phone")

PHONE_RE = re.compile(r"^(254[17]\d{8})(?:\D|$)")

KINDS = {
    "activated": {
        "label": "Pass activated",
        "description": "Sent within 5 minutes of a purchase: which pass they bought and when it ends. "
                       "It goes at any hour, since they have just paid.",
        "default": "Your {{PACKAGE}} is now active until {{EXPIRES}}. Need help? Call 0769 606 070.",
        "placeholders": {
            "PACKAGE": "The pass, e.g. Full day pass",
            "AMOUNT": "What it cost, e.g. KES 30",
            "EXPIRES": "When it ends, e.g. 6:30 PM today",
            "SITE": "The hotspot it was bought at (can be empty)",
        },
        "sample": {"PACKAGE": "Full day pass", "AMOUNT": "KES 30", "EXPIRES": "6:30 PM today", "SITE": "Kwa Mlima"},
        "options": {"frequency": "every"},
    },
    "ending": {
        "label": "Time running out",
        "description": "Sent once, when the set share of the pass has been used, so they can buy another "
                       "before it cuts off. Holds off during the overnight hours below.",
        "default": "Jasiri Net: your {{PACKAGE}} ends in {{TIME_LEFT}}, at {{EXPIRES}}. Buy another pass to stay connected.",
        "placeholders": {
            "PACKAGE": "The pass, e.g. Full day pass",
            "TIME_LEFT": "How long is left, e.g. 1 h 12 min",
            "EXPIRES": "When it ends, e.g. 6:30 PM today",
            "SITE": "The hotspot it was bought at (can be empty)",
        },
        "sample": {"PACKAGE": "Full day pass", "TIME_LEFT": "1 h 12 min", "EXPIRES": "6:30 PM today", "SITE": "Kwa Mlima"},
        "options": {"percent": 90},
    },
    "ended": {
        "label": "Pass ended",
        "description": "Sent once, a set time after a pass ends, if they haven't bought another. "
                       "Holds off during the overnight hours below.",
        "default": "Jasiri Net: your {{PACKAGE}} has ended. Connect to our WiFi and buy a new pass anytime.",
        "placeholders": {
            "PACKAGE": "The pass, e.g. Full day pass",
            "SITE": "The hotspot it was bought at (can be empty)",
        },
        "sample": {"PACKAGE": "Full day pass", "SITE": "Kwa Mlima"},
        "options": {"after_minutes": 30},
    },
}
PERCENT_RANGE = (50, 99)
AFTER_RANGE = (0, 720)


# ---- Pure helpers (tests/test_subscriber_messages.py) ----

def phone_of(username):
    """The phone number at the front of a hotspot username, or None (a voucher
    code, say, has none)."""
    m = PHONE_RE.match(username or "")
    return m.group(1) if m else None


def package_name(profile):
    """"Full day pass30" -> "Full day pass": the router's profile names end in
    the price, which reads oddly in a message that may also say the price."""
    name = re.sub(r"\s*\d+$", "", (profile or "").strip())
    return name or (profile or "").strip()


def ends_utc(expiry_seen):
    return expiry_seen - EXPIRY_TO_UTC


def format_expires(end_utc, now_utc):
    """When a pass ends, as a person reads it: "6:30 PM today",
    "6:30 PM tomorrow", "Tue 9 Dec, 6:30 PM"."""
    end = (end_utc + EXPIRY_TO_UTC)
    today = (now_utc + EXPIRY_TO_UTC).date()
    clock = end.strftime("%I:%M %p").lstrip("0")
    if end.date() == today:
        return f"{clock} today"
    if end.date() == today + timedelta(days=1):
        return f"{clock} tomorrow"
    return f"{end.strftime('%a')} {end.day} {end.strftime('%b')}, {clock}"


def format_left(left):
    """"12 min", "1 h 12 min", "2 h", "3 days 4 h"."""
    minutes = max(1, round(left.total_seconds() / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    days, hours = divmod(hours, 24)
    day_word = "day" if days == 1 else "days"
    return f"{days} {day_word} {hours} h" if hours else f"{days} {day_word}"


def remind_at(bought_utc, end_utc, percent):
    """The moment `percent` of the pass has been used."""
    return bought_utc + (end_utc - bought_utc) * (percent / 100)


def in_quiet_hours(now_utc, start, end):
    """Is Nairobi time inside [start, end)? The window may cross midnight."""
    t = (now_utc + EXPIRY_TO_UTC).time()
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end


def validate_body(kind, body):
    """An error message, or None."""
    if not body or not body.strip():
        return "Message can't be empty."
    if len(body) > MAX_LENGTH:
        return f"Message is too long (max {MAX_LENGTH} characters)."
    allowed = KINDS[kind]["placeholders"]
    unknown = sorted({m.group(1) for m in PLACEHOLDER_RE.finditer(body) if m.group(1).upper() not in allowed})
    if unknown:
        return ("Unknown placeholder " + ", ".join("{{" + u + "}}" for u in unknown)
                + ". This message can use: " + ", ".join("{{" + p + "}}" for p in allowed))
    return None


def clean_options(kind, options):
    """(options, error): only this message's own options, checked."""
    options = options or {}
    if kind == "activated":
        frequency = options.get("frequency", "every")
        if frequency not in ("every", "first"):
            return None, "Choose every purchase or first purchase only."
        return {"frequency": frequency}, None
    if kind == "ending":
        percent = options.get("percent", 90)
        if isinstance(percent, bool) or not isinstance(percent, int) or not PERCENT_RANGE[0] <= percent <= PERCENT_RANGE[1]:
            return None, f"Choose a share between {PERCENT_RANGE[0]}% and {PERCENT_RANGE[1]}%."
        return {"percent": percent}, None
    after = options.get("after_minutes", 30)
    if isinstance(after, bool) or not isinstance(after, int) or not AFTER_RANGE[0] <= after <= AFTER_RANGE[1]:
        return None, f"Choose between {AFTER_RANGE[0]} and {AFTER_RANGE[1]} minutes."
    return {"after_minutes": after}, None


def values_for(kind, purchase, now_utc):
    """The placeholder values for one purchase."""
    end = ends_utc(purchase["expiry_seen"])
    values = {"PACKAGE": package_name(purchase["profile_name"]), "SITE": purchase.get("site") or ""}
    if kind in ("activated", "ending"):
        values["EXPIRES"] = format_expires(end, now_utc)
    if kind == "activated":
        values["AMOUNT"] = f"KES {int(purchase['price_kes']):,}"
    if kind == "ending":
        values["TIME_LEFT"] = format_left(end - now_utc)
    return values


# ---- Settings ----

def _settings(cur):
    """{kind: settings} for all three, defaults filled in."""
    cur.execute("SELECT kind, enabled, enabled_at, body, options, packages, updated_at, updated_by FROM subscriber_message_settings")
    saved = {r[0]: r for r in cur.fetchall()}
    out = {}
    for kind, k in KINDS.items():
        r = saved.get(kind)
        options = dict(k["options"])
        if r and r[4]:
            options.update(r[4])
        out[kind] = {
            "enabled": bool(r and r[1]),
            "enabled_at": r[2] if r else None,
            "body": (r[3] if r and r[3] else None) or k["default"],
            "is_custom": bool(r and r[3]),
            "options": options,
            "packages": list(r[5]) if r and r[5] is not None else None,
            "updated_at": r[6] if r else None,
            "updated_by": r[7] if r else None,
        }
    return out


def _general(cur):
    cur.execute("SELECT quiet_enabled, quiet_start, quiet_end, updated_at, updated_by, sender_id FROM subscriber_message_general")
    r = cur.fetchone()
    if not r:
        return {"quiet_enabled": True, "quiet_start": datetime.strptime("21:00", "%H:%M").time(),
                "quiet_end": datetime.strptime("07:00", "%H:%M").time(), "updated_at": None, "updated_by": None,
                "sender_id": None}
    return {"quiet_enabled": r[0], "quiet_start": r[1], "quiet_end": r[2], "updated_at": r[3], "updated_by": r[4],
            "sender_id": r[5]}


# A sender name as SMS allows it: letters and digits (spaces, dots and dashes
# inside), at most 11. HostPinnacle only sends one approved on the account.
SENDER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9 .-]{0,9}[A-Za-z0-9])?$")


def clean_sender(value):
    """(sender name or None for the usual one, error or None)."""
    value = (value or "").strip()
    if not value:
        return None, None
    if len(value) > 11:
        return None, "A sender name is at most 11 characters"
    if not SENDER_RE.match(value):
        return None, "Use letters and digits only, like LIPATENWIFI"
    return value, None


def usual_sender():
    """The sender name site alerts use (HOSTPINNACLE_SENDER_ID), shown on the
    page as what an empty box means."""
    return os.environ.get("HOSTPINNACLE_SENDER_ID") or None


def _paid_packages(cur):
    """The packages a message can go to: priced and still sold, cheapest first,
    each with last week's purchases (the "about N a day" line) and its typical
    length (the "how long before the end" line under Time running out)."""
    cur.execute("SELECT profile_name, price_kes FROM hotspot_packages WHERE is_active AND NOT is_comped AND price_kes > 0 ORDER BY price_kes, profile_name")
    packages = [{"name": r[0], "label": package_name(r[0]), "price": int(r[1])} for r in cur.fetchall()]
    cur.execute(
        """
        SELECT profile_name,
               count(*) FILTER (WHERE event_type IN ('sale', 'renewal') AND price_kes > 0),
               percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM (expiry_seen - %s) - first_seen_at))
                   FILTER (WHERE event_type = 'sale')
        FROM revenue_events
        WHERE first_seen_at > now() - interval '7 days'
        GROUP BY profile_name
        """,
        (EXPIRY_TO_UTC,),
    )
    week = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    for p in packages:
        count, seconds = week.get(p["name"], (0, None))
        p["week"] = count
        # Ops sees a purchase up to 5 minutes late, so the typical gap is a
        # few minutes short of the pass: up to the next 5 minutes.
        p["minutes"] = int(math.ceil(seconds / 300) * 5) if seconds and seconds > 0 else None
    return packages


def list_for_editor():
    with db_cursor() as (conn, cur):
        settings = _settings(cur)
        general = _general(cur)
        packages = _paid_packages(cur)
        cur.execute("SELECT id, name FROM users WHERE id = ANY(%s)",
                    ([s["updated_by"] for s in settings.values() if s["updated_by"]] + [general["updated_by"] or 0],))
        names = dict(cur.fetchall())
        today_start = datetime.combine((datetime.utcnow() + EXPIRY_TO_UTC).date(), datetime.min.time()) - EXPIRY_TO_UTC
        cur.execute("""SELECT kind, status, count(*) FROM subscriber_messages
                       WHERE created_at >= %s AND revenue_event_id IS NOT NULL GROUP BY kind, status""", (today_start,))
        today = {}
        for kind, status, n in cur.fetchall():
            today.setdefault(kind, {})[status] = n
    kinds = []
    for kind, k in KINDS.items():
        s = settings[kind]
        kinds.append({
            "kind": kind, "label": k["label"], "description": k["description"],
            "enabled": s["enabled"], "body": s["body"], "default": k["default"], "is_custom": s["is_custom"],
            "options": s["options"], "packages": s["packages"],
            "placeholders": [{"name": n, "hint": h} for n, h in k["placeholders"].items()],
            "sample": k["sample"],
            "updated_at": utc_iso(s["updated_at"]), "updated_by": names.get(s["updated_by"]),
            "today": today.get(kind, {}),
        })
    return {
        "kinds": kinds,
        "packages": packages,
        "general": {
            "quiet_enabled": general["quiet_enabled"],
            "quiet_start": general["quiet_start"].strftime("%H:%M"),
            "quiet_end": general["quiet_end"].strftime("%H:%M"),
            "updated_at": utc_iso(general["updated_at"]),
            "updated_by": names.get(general["updated_by"]),
            "sender_id": general["sender_id"],
            "usual_sender": usual_sender(),
        },
    }


def save(kind, enabled, body, options, packages, user_id):
    """body None = the default wording. enabled_at moves only when a message
    is switched on, so purchases from while it was off never get one."""
    with db_cursor() as (conn, cur):
        cur.execute(
            """
            INSERT INTO subscriber_message_settings (kind, enabled, enabled_at, body, options, packages, updated_by)
            VALUES (%s, %s, CASE WHEN %s THEN now() END, %s, %s, %s, %s)
            ON CONFLICT (kind) DO UPDATE SET
                enabled = EXCLUDED.enabled,
                enabled_at = CASE WHEN EXCLUDED.enabled AND NOT subscriber_message_settings.enabled
                                  THEN now() ELSE subscriber_message_settings.enabled_at END,
                body = EXCLUDED.body, options = EXCLUDED.options, packages = EXCLUDED.packages,
                updated_by = EXCLUDED.updated_by, updated_at = now()
            """,
            (kind, enabled, enabled, body, Json(options), packages, user_id),
        )
        conn.commit()


def save_general(quiet_enabled, quiet_start, quiet_end, user_id):
    with db_cursor() as (conn, cur):
        cur.execute(
            """
            INSERT INTO subscriber_message_general (id, quiet_enabled, quiet_start, quiet_end, updated_by)
            VALUES (true, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET quiet_enabled = EXCLUDED.quiet_enabled, quiet_start = EXCLUDED.quiet_start,
                quiet_end = EXCLUDED.quiet_end, updated_by = EXCLUDED.updated_by, updated_at = now()
            """,
            (quiet_enabled, quiet_start, quiet_end, user_id),
        )
        conn.commit()


def save_sender(sender_id, user_id):
    """The sender name customer texts go out as; None = the usual one."""
    with db_cursor() as (conn, cur):
        cur.execute(
            """
            INSERT INTO subscriber_message_general (id, sender_id, updated_by) VALUES (true, %s, %s)
            ON CONFLICT (id) DO UPDATE SET sender_id = EXCLUDED.sender_id, updated_by = EXCLUDED.updated_by,
                updated_at = now()
            """,
            (sender_id, user_id),
        )
        conn.commit()


def send_test(kind, phone, body, user_id):
    """Sends `body` filled with the example values to one number, now, from
    the same sender name the real ones use, and logs it as a test. Returns
    (ok, detail)."""
    text = render(body, KINDS[kind]["sample"])
    with db_cursor() as (conn, cur):
        sender = _general(cur)["sender_id"]
    ok, response = alert_channels.send_sms(phone, text, sender_id=sender)
    with db_cursor() as (conn, cur):
        cur.execute(
            """INSERT INTO subscriber_messages (kind, phone, body, status, provider_response, sent_by, sender_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (kind, alert_channels._normalize_kenyan_phone(phone) or phone, text,
             "test_sent" if ok else "test_failed", Json(response), user_id, sender or usual_sender()),
        )
        conn.commit()
    return ok, (None if ok else (response.get("error") or response.get("reason") or "The SMS provider refused it"))


# ---- The minute run ----

_COLUMNS = """re.id, re.hotspot_username, re.profile_name, re.price_kes, re.expiry_seen, re.first_seen_at,
              re.event_type, re.monitored_site_id, COALESCE(l.name, ms.name)"""
_JOINS = """LEFT JOIN monitored_sites ms ON ms.id = re.monitored_site_id
            LEFT JOIN locations l ON l.id = ms.location_id"""
# The packages a message is set to; NULL = every paid one.
_PACKAGES = "AND (%s::text[] IS NULL OR re.profile_name = ANY(%s::text[]))"


def _rows(cur):
    return [{"id": r[0], "username": r[1], "profile_name": r[2], "price_kes": r[3], "expiry_seen": r[4],
             "first_seen_at": r[5], "event_type": r[6], "site_id": r[7], "site": r[8]} for r in cur.fetchall()]


def _due_activated(cur, setting, now):
    since = max(now - ACTIVATED_WINDOW, setting["enabled_at"] or now)
    cur.execute(
        f"""SELECT {_COLUMNS} FROM revenue_events re {_JOINS}
            WHERE re.first_seen_at >= %s AND re.event_type IN ('sale', 'renewal') AND re.price_kes > 0
              AND re.expiry_seen - %s > %s {_PACKAGES}
              AND NOT EXISTS (SELECT 1 FROM subscriber_messages m WHERE m.kind = 'activated' AND m.revenue_event_id = re.id)
            ORDER BY re.first_seen_at LIMIT %s""",
        (since, EXPIRY_TO_UTC, now, setting["packages"], setting["packages"], MAX_PER_RUN),
    )
    return _rows(cur)


def _due_ending(cur, setting, now):
    """Passes still running whose reminder time came in the last LATE_WINDOW,
    and with at least half the warning still to give: a 2-hour pass warned at
    12 minutes is not told "ends in 2 min" because Ops came back late."""
    used = setting["options"]["percent"] / 100
    cur.execute(
        f"""SELECT {_COLUMNS} FROM revenue_events re {_JOINS}
            WHERE re.expiry_seen > %s AND re.expiry_seen < %s
              AND re.event_type IN ('sale', 'renewal') AND re.price_kes > 0 {_PACKAGES}
              AND re.first_seen_at + ((re.expiry_seen - %s) - re.first_seen_at) * %s::float8 <= %s
              AND re.first_seen_at + ((re.expiry_seen - %s) - re.first_seen_at) * %s::float8 > %s
              AND (re.expiry_seen - %s) - %s >= ((re.expiry_seen - %s) - re.first_seen_at) * %s::float8
              AND NOT EXISTS (SELECT 1 FROM subscriber_messages m WHERE m.kind = 'ending' AND m.revenue_event_id = re.id)
            ORDER BY re.expiry_seen LIMIT %s""",
        (now + EXPIRY_TO_UTC, now + EXPIRY_TO_UTC + LONGEST_PASS, setting["packages"], setting["packages"],
         EXPIRY_TO_UTC, used, now, EXPIRY_TO_UTC, used, now - LATE_WINDOW,
         EXPIRY_TO_UTC, now, EXPIRY_TO_UTC, (1 - used) / 2, MAX_PER_RUN),
    )
    return _rows(cur)


def _due_ended(cur, setting, now):
    """Passes that ended `after_minutes` ago, within LATE_WINDOW."""
    after = timedelta(minutes=setting["options"]["after_minutes"])
    cur.execute(
        f"""SELECT {_COLUMNS} FROM revenue_events re {_JOINS}
            WHERE re.expiry_seen <= %s AND re.expiry_seen > %s
              AND re.event_type IN ('sale', 'renewal') AND re.price_kes > 0 {_PACKAGES}
              AND NOT EXISTS (SELECT 1 FROM subscriber_messages m WHERE m.kind = 'ended' AND m.revenue_event_id = re.id)
            ORDER BY re.expiry_seen LIMIT %s""",
        (now - after + EXPIRY_TO_UTC, now - after - LATE_WINDOW + EXPIRY_TO_UTC, setting["packages"], setting["packages"], MAX_PER_RUN),
    )
    return _rows(cur)


def _bought_again(cur, purchase, phone):
    """Has this person bought a pass that ends later? Then the reminder is
    moot. Same username, or the same phone on another device. Read through
    the expiry index: only passes ending after this one."""
    cur.execute(
        """SELECT 1 FROM revenue_events
           WHERE expiry_seen > %s AND expiry_seen < %s AND event_type IN ('sale', 'renewal')
             AND (hotspot_username = %s OR split_part(hotspot_username, '-', 1) = %s)
           LIMIT 1""",
        (purchase["expiry_seen"], purchase["expiry_seen"] + LONGEST_PASS, purchase["username"], phone or purchase["username"]),
    )
    return cur.fetchone() is not None


def _texted_before(cur, phone):
    cur.execute("SELECT 1 FROM subscriber_messages WHERE phone = %s AND kind = 'activated' AND status = 'sent' LIMIT 1", (phone,))
    return cur.fetchone() is not None


def _claim(cur, kind, purchase, phone, body, status):
    """The row that makes this message go once. None if another run has it."""
    cur.execute(
        """INSERT INTO subscriber_messages (kind, revenue_event_id, hotspot_username, phone, profile_name,
                                            monitored_site_id, body, status)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (kind, revenue_event_id) WHERE revenue_event_id IS NOT NULL DO NOTHING
           RETURNING id""",
        (kind, purchase["id"], purchase["username"], phone, purchase["profile_name"], purchase["site_id"], body, status),
    )
    row = cur.fetchone()
    return row[0] if row else None


def run_once(now=None):
    """One pass over the three messages. Returns how many SMS went out."""
    now = now or datetime.utcnow()
    with db_cursor() as (conn, cur):
        settings = _settings(cur)
        if not any(s["enabled"] for s in settings.values()):
            return 0
        general = _general(cur)
    quiet = general["quiet_enabled"] and in_quiet_hours(now, general["quiet_start"], general["quiet_end"])
    sender = general["sender_id"]
    finders = {"activated": _due_activated, "ending": _due_ending, "ended": _due_ended}
    sent = 0
    for kind, setting in settings.items():
        if not setting["enabled"]:
            continue
        outbox = []
        with db_cursor() as (conn, cur):
            for purchase in finders[kind](cur, setting, now):
                phone = phone_of(purchase["username"])
                if kind == "activated" and setting["options"]["frequency"] == "first" and (
                        purchase["event_type"] != "sale" or (phone and _texted_before(cur, phone))):
                    continue
                if kind in ("ending", "ended") and _bought_again(cur, purchase, phone):
                    continue
                body = render(setting["body"], values_for(kind, purchase, now))
                if not phone:
                    status = "skipped_no_phone"
                elif kind != "activated" and quiet:
                    status = "skipped_quiet_hours"
                else:
                    status = "sending"
                claim = _claim(cur, kind, purchase, phone, body, status)
                if claim and status == "sending":
                    outbox.append((claim, phone, body))
            conn.commit()
        for claim, phone, body in outbox:
            ok, response = alert_channels.send_sms(phone, body, sender_id=sender)
            with db_cursor() as (conn, cur):
                cur.execute("UPDATE subscriber_messages SET status = %s, provider_response = %s, sender_id = %s WHERE id = %s",
                            ("sent" if ok else "failed", Json(response), sender or usual_sender(), claim))
                conn.commit()
            sent += ok
    return sent


_last_run = 0.0
_lock = threading.Lock()


def run_if_due():
    """After each Hotspot heartbeat. At most once a minute, one at a time;
    never raises."""
    global _last_run
    if time.monotonic() - _last_run < RUN_EVERY_SECONDS or not _lock.acquire(blocking=False):
        return
    try:
        _last_run = time.monotonic()
        sent = run_once()
        if sent:
            log.info("subscriber messages: sent %s", sent)
    except Exception:
        log.exception("subscriber messages: the run failed; it tries again in a minute")
    finally:
        _lock.release()


# ---- Reports > SMS Status ----

def list_log(since, until, kind=None, status=None, limit=200):
    """Newest first, with a count per status for the whole period (the
    status filter narrows the rows, not the counts)."""
    where, params = ["m.created_at >= %s", "m.created_at < %s"], [since, until]
    if kind:
        where.append("m.kind = %s")
        params.append(kind)
    with db_cursor() as (conn, cur):
        cur.execute(f"SELECT m.status, count(*) FROM subscriber_messages m WHERE {' AND '.join(where)} GROUP BY m.status", params)
        counts = dict(cur.fetchall())
        if status:
            where.append("m.status = %s")
            params.append(status)
        cur.execute(
            f"""SELECT m.id, m.kind, m.status, m.phone, m.profile_name, COALESCE(l.name, ms.name),
                       m.body, m.provider_response, m.created_at, u.name
                FROM subscriber_messages m
                LEFT JOIN monitored_sites ms ON ms.id = m.monitored_site_id
                LEFT JOIN locations l ON l.id = ms.location_id
                LEFT JOIN users u ON u.id = m.sent_by
                WHERE {" AND ".join(where)}
                ORDER BY m.created_at DESC, m.id DESC LIMIT %s""",
            (*params, limit),
        )
        rows = [{"id": r[0], "kind": r[1], "status": r[2], "phone": r[3],
                 "package": package_name(r[4]) if r[4] else None, "site": r[5], "body": r[6],
                 "provider_response": r[7], "sent_at": utc_iso(r[8]), "tested_by": r[9]} for r in cur.fetchall()]
    return {"counts": counts, "rows": rows}
