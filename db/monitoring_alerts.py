"""Phase 4.8 — Alerting. Turns site_status_log transitions into debounced,
flap-aware, quiet-hours-respecting alerts across three channels: in-app
(notifications table), SMS and WhatsApp (db/alert_channels.py).

WHY A SEPARATE PASS, NOT INLINE IN ingest_snapshot(). site_status_log stays
a pure transition record (0006's design) — every state CHANGE gets a row,
immediately, with no notion of "was this real". Alerting needs a different
question: "has this SPECIFIC drop lasted long enough to bother anyone", and
answering it requires looking at elapsed time since a past transition, not
just reacting to the transition itself. site_alert_episodes (0012) is that
missing piece of state: one open row per site for as long as it is down or
flapping, closed the moment it's next seen online. This module is called as
a FastAPI background task right after an ingest POST returns (same pattern
as monitoring_retention.run_if_due) — it runs on its own transaction,
after ingest_snapshot's has already committed, so a slow SMS provider can
never make the router's heartbeat POST hang.

DEBOUNCE + ESCALATION. A site isn't alerted the instant it goes offline —
only once it has stayed offline for SCHEDULE_MINUTES[0] (5 min). Below
that, a blip closes its episode silently on recovery (nothing was ever
sent, so there's nothing to report "back online" from). Past that first
alert, SCHEDULE_MINUTES is a fixed list of "still down" checkpoints
(5, 15, 30, 60min, then 1.5h through 5h, then hourly to 12h) — each one
crossed sends exactly one reminder and advances episode.escalation_step,
so a re-run of this function seconds later never double-sends. Past the
schedule's last entry (12h) the episode goes quiet on its own: still open,
still logged, just nothing left to send. Recovery at any point ends the
schedule automatically — a resolved episode is no longer in open_by_site,
so nothing here has to separately "cancel" a timer.

FLAPPING. FLAP_THRESHOLD transitions within FLAP_WINDOW moves an episode
into the 'flapping' state, which sends exactly one alert and then goes
quiet — see PHASES.md 4.8: "a site bouncing 40 times a night reads green on
any single poll" is the failure mode being avoided, but the fix must not be
40 alerts either. Detection is unchanged and stays trigger-based, not
time-debounced — only its message copy and its rate-limit treatment
(see RATE_LIMITED_KINDS) changed when escalation was added.

BUNDLING (Owner's call 2026-09-23, revised same day from an earlier
5-site/"likely a power failure" design). Whenever BUNDLE_MIN_SITES (2) or
more sites are down AT THE SAME MOMENT, any one of them reaching its own
scheduled checkpoint sends ONE combined message covering every currently-
down site, instead of that site's normal solo down/still_down message. No
cause is named or assumed in the wording any more — "possible power
failure" was dropped because it isn't a safe inference at 2 sites and
isn't needed at high counts either; see db/alert_templates.py's mass_down.

Each site keeps its own independent escalation clock (SCHEDULE_MINUTES),
counted from its own opened_at, and NOTHING here ever resets or borrows
another site's clock. A site joining or leaving the down group is never
itself a reason to send anything — the trigger is always some site's own
pre-existing scheduled checkpoint arriving; only what that checkpoint's
send looks like (solo vs. bundled) and who it names is decided fresh, in
the instant it fires, from whoever else happens to be down right then.
(The alternative — resetting the whole group's clock to whichever site
joined most recently — was explicitly rejected: a slow trickle of
staggered outages would keep resetting to "5 min" forever and the
escalation ladder would never taper.) Two consequences worth being
explicit about: (1) a single site's messages can legitimately alternate
between solo and bundled framing over the life of one outage as other
sites come and go around it — expected, not a bug; (2) if two sites'
clocks happen to fire in the very same evaluation pass, that's still
exactly one combined message per recipient, never two near-identical ones
— see _deliver_bundle's "one message per subscriber per send".

The combined message carries a battery dispatch plan for every site
currently down AND not acknowledged (ranked the same way as below: most
people online first, today's revenue as the tiebreak), not just the sites
whose own clock happened to fire this pass. Acknowledged sites (Owner's
call 2026-10-14, reversing the original "down is a physical fact" rule)
are left out of the plan and out of the 2-site threshold entirely — "send
a battery there" is a request to act, and someone has already said they're
handling that site, so listing it again is noise and can send the one
charged battery to a site that's already being dealt with. One
acknowledged site plus one unacknowledged one is therefore a solo
message about the unacknowledged one. Quiet-hours sites still count, as
before. A site under its own 5-minute debounce (SCHEDULE_MINUTES[0])
never counts either, for itself or anyone else's bundle — the debounce
exists precisely so a blip is never announced, and folding it into
someone else's message the moment it appears would defeat that. (PHASES.md 4.8's router-restart marker, which
would let a CCR reboot be told apart from a real outage, still needs a
router-side startup script and isn't built.)

QUIET HOURS, the global SEND WINDOW (db/alert_settings.py, Configs > SMS
Templates) and ACKNOWLEDGEMENT all suppress SENDING, never the episode
itself — site_status_log and the Status page are unaffected either way.
A reminder that came due while muted goes out once when the mute lifts, and
the escalation step jumps past every checkpoint already crossed (see
`next_step` in _evaluate) — otherwise a site that was down all night would
fire one catch-up reminder per poll the moment the window opened.

MONEY. No alert body in this file ever includes a revenue figure — see
PHASES.md 4.4's "gating covers ... alert message bodies". Down/recovered/
flapping messages structurally can't for state-only alerts; the battery
recommendation below DOES read revenue_events, but only ever to rank
sites internally — see "BATTERY RECOMMENDATION" for the line that rule
still draws.

BATTERY RECOMMENDATION (Task 3, 2026-09-23). At escalation step 1 (the
15-minute "still down" reminder — SCHEDULE_MINUTES[1]), a down alert
names which battery to bring: the confirmed-charged, currently-At-Base
battery that has worked least (fewest trips in 30 days, then rested
longest, then fewest trips ever; see least_used_first). This is the ONE place
monitoring reads outside its own domain — `batteries`/`battery_movements`
— a deliberate, documented amendment to the isolation invariant (see
PHASES.md, 2026-09-23 and ARCHITECTURE.md's matching section), not drift:
read-only, one direction (this file imports FROM db.batteries; that
module has zero awareness this file exists), never joined into a
battery-domain query.

When more than one site hits step 1 in the same pass, they're ranked by
two INTERNAL-ONLY signals — sessions_at_drop (how many people were online
when it fell), then today's revenue as a tiebreaker — and handed out the
best still-available battery in that order, greedily, so two sites
escalating together are never told to send the same physical battery.
Per PHASES.md 4.4, revenue ranks sites but is NEVER the number printed —
a message can say a site is ahead in priority, never by how much money;
revenue never even enters the returned {site_id: {...}} structure below,
only the sort order, so there's no path for it to leak into a rendered
message. The bundled path (see BUNDLING) uses the same ranking for its
dispatch plan.

MESSAGE WORDING lives in db/alert_templates.py (defaults) and the
alert_message_templates table (edits made in the app) — this file only
works out the values that fill each template's {{PLACEHOLDERS}}.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from db import alert_settings, onu_alerts
from db.alert_channels import send_sms, send_whatsapp
from db.alert_templates import load_all as load_templates, render as render_template
from db.connection import db_cursor, now_eat
from db.notifications import create as create_notification

log = logging.getLogger(__name__)

# Minutes-since-down at which a "still down" reminder goes out. Index 0
# (5 min) is the original debounce threshold — below it, nothing is ever
# sent. Each later checkpoint crossed sends exactly one reminder (never a
# range, never repeated) and advances site_alert_episodes.escalation_step
# (migration 0013) by one, so this list is also literally "how many sends
# the fast schedule can produce": len(SCHEDULE_MINUTES) = 7. After that
# the twice-daily reminders take over (see below the list).
# 2026-11-11 (owner): the old 16-step list (every 30–60 min up to 12 h) was
# crying wolf. Now 7 messages over 8 hours, then — or as soon as someone
# acknowledges the site — one reminder at each of
# alert_settings.DAILY_REMINDER_TIMES (08:00 and 16:00 EAT) until it's back.
SCHEDULE_MINUTES = [5, 15, 30, 60, 180, 360, 480]

# A site that changes state this many times within this window is flapping,
# not down — one alert, then silence until it settles (leaves the window
# with no further transition).
FLAP_WINDOW = timedelta(minutes=15)
FLAP_THRESHOLD = 4

# SMS/WhatsApp are rate-limited per site per hour (PHASES.md 4.8); in-app
# never is — it costs nothing and a bell icon is not spam.
#
# THIS APPLIES TO FLAPPING ONLY. Down-alert escalation (SCHEDULE_MINUTES
# above) deliberately BYPASSES this limiter — it is already self-limiting by
# construction (~4 sends in hour one, tapering to one an hour, one send per
# checkpoint ever), and running it through the same hourly cap would eat an
# episode's only two sends in its first five minutes and go silent for the
# rest of the hour. A recovery is likewise exempt — it fires at most once
# per episode, never a burst. Flapping is the one kind that CAN legitimately
# burst (a site opening several short flapping episodes back to back), so
# it is the one kind checked against RATE_LIMITED_KINDS below. If a new
# alert kind is ever added, decide explicitly which side of that line it's
# on — don't let it silently inherit either behaviour.
EXTERNAL_RATE_LIMIT_WINDOW = timedelta(hours=1)
EXTERNAL_RATE_LIMIT_MAX = 1
RATE_LIMITED_KINDS = {"flapping"}

# See "BUNDLING" above. 2, not some larger "this looks like a real mass
# event" number — the point is per-recipient SMS count, not a judgement
# about cause, and that's worth collapsing into one message starting at
# the second site.
BUNDLE_MIN_SITES = 2


def evaluate_and_notify():
    """Entry point for the background task. Never raises — an alerting bug
    must never take down the ingest endpoint that calls it."""
    try:
        _evaluate()
    except Exception:
        log.exception("alert evaluation failed")


# ---- Per-user subscription (Settings > Notifications) ----

def get_subscription(user_id):
    """No-row default is opt-out, not opt-in: all three channels start on,
    and Settings > Notifications is where someone switches one off for
    themselves. Applies immediately to every current no-row user too, not
    just future ones — a deliberate choice (reach over cost-control) made
    2026-09-23 when this shipped, not a side effect of how it's coded."""
    with db_cursor() as (conn, cur):
        cur.execute(
            "SELECT in_app_enabled, sms_enabled, whatsapp_enabled FROM monitoring_alert_subscriptions WHERE user_id = %s",
            (user_id,),
        )
        row = cur.fetchone()
    if row is None:
        return {"in_app_enabled": True, "sms_enabled": True, "whatsapp_enabled": True}
    return {"in_app_enabled": row[0], "sms_enabled": row[1], "whatsapp_enabled": row[2]}


def set_subscription(user_id, in_app_enabled, sms_enabled, whatsapp_enabled):
    with db_cursor() as (conn, cur):
        cur.execute(
            """
            INSERT INTO monitoring_alert_subscriptions (user_id, in_app_enabled, sms_enabled, whatsapp_enabled)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE
                SET in_app_enabled = EXCLUDED.in_app_enabled,
                    sms_enabled = EXCLUDED.sms_enabled,
                    whatsapp_enabled = EXCLUDED.whatsapp_enabled,
                    updated_at = now()
            """,
            (user_id, in_app_enabled, sms_enabled, whatsapp_enabled),
        )
        conn.commit()


def admin_set_channels(user_id, sms_enabled, whatsapp_enabled):
    """The admin-facing counterpart to set_subscription (Settings >
    Notifications, self-service, all three channels). This one only ever
    touches sms_enabled/whatsapp_enabled — never in_app_enabled, which
    stays whatever the user themselves has it as. Same table, same
    columns, last write wins between this and the user's own Settings
    page; no locking or conflict handling, same as every other
    admin-edits-a-user's-row action in this app (see users.py PATCH)."""
    with db_cursor() as (conn, cur):
        cur.execute(
            """
            INSERT INTO monitoring_alert_subscriptions (user_id, in_app_enabled, sms_enabled, whatsapp_enabled)
            VALUES (%s, true, %s, %s)
            ON CONFLICT (user_id) DO UPDATE
                SET sms_enabled = EXCLUDED.sms_enabled,
                    whatsapp_enabled = EXCLUDED.whatsapp_enabled,
                    updated_at = now()
            """,
            (user_id, sms_enabled, whatsapp_enabled),
        )
        conn.commit()


# ---- Message text ----

def _format_duration(td):
    total_minutes = max(0, int(td.total_seconds() // 60))
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


# Every function below takes `t`, the {kind: body} dict from
# alert_templates.load_all() — the wording itself lives there (editable in
# the app), these only work out the values that go into it.

def _down_message(t, name, sessions_at_drop, opened_at_eat, step, downtime, battery_recommended="", battery_none=""):
    """step 0 is the original "just went down" alert; every later checkpoint
    is a "still down" reminder — the headcount at the moment it dropped
    stops being the interesting number by then, so it's dropped in favour
    of how long it's actually been. battery_recommended/battery_none (step
    1 only — see "BATTERY RECOMMENDATION" in the file header) fill
    {{BATTERY_RECOMMENDED}}/{{BATTERY_NONE}}; exactly one is ever non-empty
    at a time (see _battery_slots)."""
    since = opened_at_eat.strftime("%H:%M")
    if step == 0:
        people = str(sessions_at_drop) if sessions_at_drop is not None else "unknown"
        return render_template(t["down"], {"SITE_NAME": name, "PEOPLE_ONLINE": people, "DOWN_SINCE": since})
    return render_template(t["still_down"], {
        "SITE_NAME": name, "DURATION": _format_duration(downtime), "DOWN_SINCE": since,
        "BATTERY_RECOMMENDED": battery_recommended or "", "BATTERY_NONE": battery_none or "",
    })


def _battery_slots(t, assignment):
    """Turns one _battery_recommendations() entry into the two sentences
    that fill {{BATTERY_RECOMMENDED}}/{{BATTERY_NONE}} in still_down —
    returns (recommended_text, none_text), exactly one of which is ever
    non-empty. Priority wording only appears when there was something to
    rank against (of > 1) — a lone escalating site gets a plain
    recommendation, not "priority 1 of 1", which would just be noise.
    Never mentions sessions or revenue, the two signals that decided the
    ranking — only the rank itself, per PHASES.md 4.4."""
    if assignment is None:
        return "", ""
    battery = assignment["battery"]
    priority = f"(priority {assignment['rank']} of {assignment['of']})" if assignment["of"] > 1 else ""
    if battery is None:
        return "", render_template(t["battery_none"], {"PRIORITY": priority})
    return render_template(t["battery_recommended"], {"BATTERY": battery["battery_number"], "PRIORITY": priority}), ""


def _recovery_message(t, name, downtime):
    return render_template(t["recovered"], {"SITE_NAME": name, "DURATION": _format_duration(downtime)})


def _flap_message(t, name, flap_count):
    return render_template(t["flapping"], {
        "SITE_NAME": name, "FLAP_COUNT": flap_count,
        "WINDOW_MINUTES": int(FLAP_WINDOW.total_seconds() // 60),
    })


def _name_list(names, limit=6):
    shown = ", ".join(names[:limit])
    return f"{shown} and {len(names) - limit} more" if len(names) > limit else shown


def _battery_plan(ranked):
    """ranked: [(site name, battery dict or None)], highest priority first —
    batteries were handed out greedily in that same order, so the ones that
    got a battery are always a prefix of the list. The rest keep their
    numbering so whoever's dispatching knows which site is next the moment
    another battery is charged or comes back."""
    with_battery = [(n, b) for n, b in ranked if b is not None]
    without = [n for n, b in ranked if b is None]
    if not with_battery:
        numbered = [f"{i}. {n}" for i, n in enumerate(without, 1)]
        return f"No charged battery at base. Priority when one is: {_name_list(numbered)}."
    plan = "Send batteries: " + ", ".join(
        f"{i}. {n} ({b['battery_number']})" for i, (n, b) in enumerate(with_battery, 1)
    ) + "."
    if without:
        start = len(with_battery) + 1
        numbered = [f"{i}. {n}" for i, n in enumerate(without, start)]
        plan += f" Next if more free up: {_name_list(numbered)}."
    return plan


def _bundle_message(t, ranked):
    """ranked: every site currently down (not just the ones whose own
    clock fired this pass — see BUNDLING), highest battery priority
    first."""
    return render_template(t["mass_down"], {
        "SITE_COUNT": len(ranked),
        "SITE_NAMES": _name_list([n for n, _ in ranked]),
        "BATTERY_PLAN": _battery_plan(ranked),
    })


# ---- Recipients ----

def load_recipients(cur):
    """Everyone with sites:receive_alerts (admins always qualify, same rule
    as every other permission check in this codebase), each with their own
    channel opt-in — default is all three channels ON for a user with no
    subscription row yet (opt-out, not opt-in — see get_subscription).
    Public (not underscore-prefixed): also called from
    db/monitoring_reconciliation.py (Phase 4.9) so a confirm-online
    mismatch notifies the same people, not a second hand-picked list."""
    cur.execute(
        """
        SELECT u.id, u.name, u.phone,
               COALESCE(s.in_app_enabled, true), COALESCE(s.sms_enabled, true), COALESCE(s.whatsapp_enabled, true)
        FROM users u
        LEFT JOIN monitoring_alert_subscriptions s ON s.user_id = u.id
        WHERE u.status = 'active' AND (
            u.role = 'admin'
            OR u.role_id IN (
                SELECT role_id FROM role_permissions
                WHERE section = 'sites' AND action = 'receive_alerts' AND allowed
            )
        )
        """
    )
    return [
        {"id": r[0], "name": r[1], "phone": r[2], "in_app": r[3], "sms": r[4], "whatsapp": r[5]}
        for r in cur.fetchall()
    ]


def list_recipients():
    """load_recipients() needs a cursor because both its other callers
    (_evaluate below, monitoring_reconciliation.record_confirmation) are
    already inside one. The admin "Alert Recipients" view (routers/
    monitoring.py) isn't, so it gets this standalone wrapper instead."""
    with db_cursor() as (conn, cur):
        return load_recipients(cur)


# ---- Delivery ----

def _log_delivery(cur, episode_id, site_id, user_id, channel, kind, recipient, status, response):
    cur.execute(
        """
        INSERT INTO alert_deliveries
            (episode_id, monitored_site_id, user_id, channel, kind, recipient, status, provider_response)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (episode_id, site_id, user_id, channel, kind, recipient, status,
         json.dumps(response) if response is not None else None),
    )


def _under_rate_limit(cur, site_id, channel):
    cur.execute(
        """
        SELECT count(*) FROM alert_deliveries
        WHERE monitored_site_id = %s AND channel = %s AND status = 'sent'
          AND sent_at > now() - %s
        """,
        (site_id, channel, EXTERNAL_RATE_LIMIT_WINDOW),
    )
    return cur.fetchone()[0] < EXTERNAL_RATE_LIMIT_MAX


def _deliver(cur, episode_id, site_id, kind, title, message, recipients):
    """One episode, one site, one message — the ordinary (non-mass) path."""
    for r in recipients:
        if r["in_app"]:
            create_notification(r["id"], f"site_{kind}", title, message, link=f"site-detail/{site_id}")
            _log_delivery(cur, episode_id, site_id, r["id"], "in_app", kind, None, "sent", None)
        if r["sms"] and r["phone"]:
            if kind in RATE_LIMITED_KINDS and not _under_rate_limit(cur, site_id, "sms"):
                _log_delivery(cur, episode_id, site_id, r["id"], "sms", kind, r["phone"], "rate_limited", None)
            else:
                ok, resp = send_sms(r["phone"], message)
                _log_delivery(cur, episode_id, site_id, r["id"], "sms", kind, r["phone"], "sent" if ok else "failed", resp)
        if r["whatsapp"] and r["phone"]:
            if kind in RATE_LIMITED_KINDS and not _under_rate_limit(cur, site_id, "whatsapp"):
                _log_delivery(cur, episode_id, site_id, r["id"], "whatsapp", kind, r["phone"], "rate_limited", None)
            else:
                ok, resp = send_whatsapp(r["phone"], message)
                _log_delivery(cur, episode_id, site_id, r["id"], "whatsapp", kind, r["phone"],
                               "sent" if ok else "not_configured", resp)


def _deliver_bundle(cur, episodes, message, recipients):
    """Same message, sent ONCE per recipient per channel, covering every
    site in `episodes` (every site currently down, per BUNDLING — not only
    the sites whose own clock fired this pass) — never N near-identical
    texts for one bundled moment. One audit row per (site, channel,
    recipient) underneath regardless, so each site's own alert history stays
    accurate even though nothing was actually sent N times. Always kind
    'down' (only the down-escalation path bundles), which is outside
    RATE_LIMITED_KINDS — no rate-limit check here on purpose, same as
    individual down-alert escalation."""
    title = f"{len(episodes)} sites down at once"
    for r in recipients:
        if r["in_app"]:
            create_notification(r["id"], "site_down", title, message, link="status")
        sent_sms = send_sms(r["phone"], message) if r["sms"] and r["phone"] else None
        sent_whatsapp = send_whatsapp(r["phone"], message) if r["whatsapp"] and r["phone"] else None
        for e in episodes:
            site_id, episode_id = e["site_id"], e["episode_id"]
            if r["in_app"]:
                _log_delivery(cur, episode_id, site_id, r["id"], "in_app", "down", None, "sent", None)
            if sent_sms is not None:
                ok, resp = sent_sms
                _log_delivery(cur, episode_id, site_id, r["id"], "sms", "down", r["phone"], "sent" if ok else "failed", resp)
            if sent_whatsapp is not None:
                ok, resp = sent_whatsapp
                _log_delivery(cur, episode_id, site_id, r["id"], "whatsapp", "down", r["phone"],
                               "sent" if ok else "not_configured", resp)


# ---- Battery recommendation (Task 3) ----
# Reads batteries/battery_movements — see the file header's "BATTERY
# RECOMMENDATION" note and PHASES.md's 2026-09-23 amendment. Every query in
# this section is read-only and lives here, not in db/batteries.py — the
# dependency runs one direction only.

# How far back a movement counts as a "recent removal". There is no
# explicit removal tag in battery_movements.reason (only 'site_down' /
# 'storage' / blank) — a move AWAY from somewhere (from_location_id IS NOT
# NULL) is the closest proxy this schema has. 30 days: long enough that a
# battery resting after a busy week isn't penalized forever, short enough
# that a battery worked hard six months ago and idle since reads as available.
REMOVAL_COUNT_WINDOW = timedelta(days=30)


def _usage(cur, battery_ids):
    """{battery_id: (removals in the last 30 days, removals ever, last move
    time or None)} — every input to "which battery has worked least"."""
    if not battery_ids:
        return {}
    cur.execute(
        """
        SELECT battery_id,
               count(*) FILTER (WHERE from_location_id IS NOT NULL AND created_at > now() - %s),
               count(*) FILTER (WHERE from_location_id IS NOT NULL),
               max(created_at)
        FROM battery_movements
        WHERE battery_id = ANY(%s) AND status != 'cancelled'
        GROUP BY battery_id
        """,
        (REMOVAL_COUNT_WINDOW, battery_ids),
    )
    return {r[0]: (r[1], r[2], r[3]) for r in cur.fetchall()}


def least_used_first(candidates, usage):
    """Fewest trips out in the last 30 days first. Ties (common: several at
    0) go to the battery that has RESTED LONGEST (oldest last move; never
    moved counts as rested longest), then the fewest trips ever, and only
    then the battery number. Before 2026-11-11 ties went straight to the
    lowest number, so the same battery kept being picked without anyone
    noticing (owner's report)."""
    oldest = datetime.min

    def key(b):
        recent, ever, last = usage.get(b["id"], (0, 0, None))
        return (recent, last or oldest, ever, b["battery_number"])
    return sorted(candidates, key=key)


def _available_batteries(cur):
    """Active, confirmed-charged (charge_status='charged' — a human said
    so; there is no live telemetry in this codebase), currently sitting At
    Base (not already pending/in-transit/deployed elsewhere) — sorted by
    lowest recent removal count first, battery_number as a deterministic
    tiebreak. Reuses db.batteries.get_all_batteries()'s own status
    computation rather than re-deriving "At Base" here a second time in a
    way that could quietly drift from the Batteries page's own definition.
    Ordered by least_used_first()."""
    from db.batteries import get_all_batteries
    candidates = [b for b in get_all_batteries() if b["status"] == "At Base" and b["charge_status"] == "charged"]
    if not candidates:
        return []
    return least_used_first(candidates, _usage(cur, [b["id"] for b in candidates]))


def _eat_day_start_utc():
    """Start of today in EAT, as the naive UTC datetime this schema's
    timestamp columns store — same definition db/monitoring.py's own
    (private) version uses, kept as a small local copy rather than an
    import across module-privacy lines for one helper."""
    start_eat = now_eat().replace(hour=0, minute=0, second=0, microsecond=0)
    return start_eat.astimezone(timezone.utc).replace(tzinfo=None)


def _today_revenue_by_site(cur, site_ids):
    """INTERNAL ranking input only — never appears in an alert body
    (PHASES.md 4.4). Same shape as db/monitoring.py's own today-revenue
    query, kept separate rather than imported since it's three lines and
    this file's amendment is scoped to batteries/battery_movements, not a
    general license to reach into db/monitoring.py's internals either."""
    if not site_ids:
        return {}
    cur.execute(
        """
        SELECT monitored_site_id, COALESCE(sum(price_kes), 0)
        FROM revenue_events
        WHERE monitored_site_id = ANY(%s) AND first_seen_at >= %s AND event_type <> 'baseline'
        GROUP BY monitored_site_id
        """,
        (site_ids, _eat_day_start_utc()),
    )
    return {r[0]: float(r[1]) for r in cur.fetchall()}


def _battery_recommendations(cur, sites_needing):
    """sites_needing: [{'site_id', 'sessions_at_drop'}, ...] — every site
    hitting escalation step 1 (the first "still down" reminder, 15min) in
    this pass, or every site in a mass event. Ranked by two internal-only
    signals, per PHASES.md 4.4:
    sessions_at_drop (people online at the moment it fell) first, today's
    revenue as a tiebreaker — never the figures themselves, just the
    ordering they produce. The best still-available battery is then handed
    out greedily in that order, so two sites escalating together are never
    both told to send the same physical battery.

    Returns {site_id: {'rank': int, 'of': int, 'battery': dict|None}}.
    """
    if not sites_needing:
        return {}
    revenue_by_site = _today_revenue_by_site(cur, [s["site_id"] for s in sites_needing])
    ranked = sorted(
        sites_needing,
        key=lambda s: (-(s["sessions_at_drop"] or 0), -revenue_by_site.get(s["site_id"], 0.0)),
    )
    pool = _available_batteries(cur)
    return {
        s["site_id"]: {"rank": i + 1, "of": len(ranked), "battery": pool[i] if i < len(pool) else None}
        for i, s in enumerate(ranked)
    }


# ---- Core evaluation ----

def _in_quiet_hours(quiet_start, quiet_end):
    if quiet_start is None or quiet_end is None:
        return False
    now = now_eat().time()
    if quiet_start <= quiet_end:
        return quiet_start <= now <= quiet_end
    return now >= quiet_start or now <= quiet_end  # wraps midnight, e.g. 22:00-06:00


def _sessions_before(cur, site_id, before_ts):
    cur.execute(
        """
        SELECT sessions FROM site_session_counts
        WHERE monitored_site_id = %s AND received_at < %s
        ORDER BY received_at DESC, id DESC LIMIT 1
        """,
        (site_id, before_ts),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _count_recent_transitions(cur, site_id, since):
    cur.execute(
        """
        SELECT count(*) FROM site_status_log
        WHERE monitored_site_id = %s AND received_at >= %s AND state IN ('online', 'offline')
        """,
        (site_id, since),
    )
    return cur.fetchone()[0]


def _evaluate():
    now = datetime.utcnow()
    t = load_templates()
    window_open = alert_settings.is_open(alert_settings.get())

    with db_cursor() as (conn, cur):
        # Only 'pppoe' sites can ever report 'offline' today — 'activity'
        # sites can only be online/unknown by design (Correction 6: absence
        # of sessions is never treated as proof of an outage). 'ping' (4.6)
        # isn't implemented in ingest_snapshot yet either, so it can't
        # produce 'offline' rows to react to.
        cur.execute(
            """
            SELECT ms.id, COALESCE(l.name, ms.name, 'VLAN ' || ms.vlan_id),
                   ms.quiet_hours_start, ms.quiet_hours_end
            FROM monitored_sites ms LEFT JOIN locations l ON l.id = ms.location_id
            WHERE ms.is_active AND ms.liveness_source = 'pppoe'
            """
        )
        sites = {r[0]: {"name": r[1], "quiet_start": r[2], "quiet_end": r[3]} for r in cur.fetchall()}
        if not sites:
            conn.commit()
            return

        site_ids = list(sites)
        cur.execute(
            """
            SELECT DISTINCT ON (monitored_site_id) monitored_site_id, state, received_at
            FROM site_status_log
            WHERE monitored_site_id = ANY(%s)
            ORDER BY monitored_site_id, received_at DESC, id DESC
            """,
            (site_ids,),
        )
        latest = {r[0]: {"state": r[1], "since": r[2]} for r in cur.fetchall()}

        cur.execute(
            """
            SELECT id, monitored_site_id, opened_at, state, flap_count,
                   down_alert_sent_at, flapping_alert_sent_at, escalation_step
            FROM site_alert_episodes WHERE resolved_at IS NULL
            """
        )
        open_by_site = {
            r[1]: {"id": r[0], "opened_at": r[2], "state": r[3], "flap_count": r[4],
                   "down_alert_sent_at": r[5], "flapping_alert_sent_at": r[6], "escalation_step": r[7]}
            for r in cur.fetchall()
        }

        cur.execute("SELECT monitored_site_id, acknowledged_at FROM site_acknowledgements WHERE cleared_at IS NULL")
        acked_at = dict(cur.fetchall())
        acked = set(acked_at)

        recipients = load_recipients(cur)
        # Hotspot sites down because their fibre ONU is LOS: the LOS alert
        # speaks for them (owner, 2026-11-11), so they get no down, still
        # down, reminder or flapping message, and stay out of bundles and
        # battery picks. The episode is still opened and tracked; if the
        # fibre comes back while the site stays down, its own schedule
        # resumes with one catch-up "still down".
        los = onu_alerts.los_sites(cur)

        pending_down = []    # sites whose OWN escalation clock fires this pass
        daily_reminders = [] # sites due their 08:00 / 16:00 reminder this pass
        currently_down = {}  # every non-flapping down site, fired or not — see BUNDLING

        for site_id, info in sites.items():
            st = latest.get(site_id)
            episode = open_by_site.get(site_id)
            # Outside the global send window every site is muted the same
            # way a site's own quiet hours mute it — sending only, never
            # the episode.
            quiet = not window_open or _in_quiet_hours(info["quiet_start"], info["quiet_end"])

            if st and st["state"] == "offline":
                if episode is None:
                    sessions = _sessions_before(cur, site_id, st["since"])
                    cur.execute(
                        """
                        INSERT INTO site_alert_episodes (monitored_site_id, opened_at, sessions_at_drop)
                        VALUES (%s, %s, %s) RETURNING id
                        """,
                        (site_id, st["since"], sessions),
                    )
                    episode = {"id": cur.fetchone()[0], "opened_at": st["since"], "state": "down",
                               "flap_count": 0, "down_alert_sent_at": None, "flapping_alert_sent_at": None,
                               "escalation_step": 0}

                if site_id in los:
                    continue

                flap_count = _count_recent_transitions(cur, site_id, now - FLAP_WINDOW)
                if flap_count >= FLAP_THRESHOLD and episode["state"] != "flapping":
                    cur.execute(
                        "UPDATE site_alert_episodes SET state = 'flapping', flap_count = %s WHERE id = %s",
                        (flap_count, episode["id"]),
                    )
                    episode["state"] = "flapping"
                    if episode["flapping_alert_sent_at"] is None and site_id not in acked and not quiet:
                        title = f"{info['name']} is flapping"
                        message = _flap_message(t, info["name"], flap_count)
                        _deliver(cur, episode["id"], site_id, "flapping", title, message, recipients)
                        cur.execute(
                            "UPDATE site_alert_episodes SET flapping_alert_sent_at = now() WHERE id = %s",
                            (episode["id"],),
                        )
                    continue

                if episode["state"] == "flapping":
                    continue  # stays quiet until it settles and is next seen online

                sessions_at_drop = _sessions_before(cur, site_id, st["since"])
                down_for = now - episode["opened_at"]
                step = episode["escalation_step"]

                # Past its own 5-minute debounce (SCHEDULE_MINUTES[0]) — it
                # counts toward the bundling group from here on, whether or
                # not ITS OWN clock happens to fire this pass, and whether
                # or not it's in quiet hours. Acknowledged sites don't (see
                # BUNDLING in the file header): they're already being
                # handled, so they're neither counted nor sent a battery. A
                # site under 5 minutes down stays out too — the debounce
                # exists so a blip is never announced, in its own alert OR
                # anyone else's bundled one.
                if down_for >= timedelta(minutes=SCHEDULE_MINUTES[0]) and site_id not in acked:
                    currently_down[site_id] = {
                        "site_id": site_id, "episode_id": episode["id"], "name": info["name"],
                        "sessions_at_drop": sessions_at_drop,
                    }

                # Schedule exhausted (12h) — episode stays open and logged,
                # just nothing left to send. Also covers acked/quiet, which
                # suppress sending without ever advancing step, so the
                # reminder due while muted still fires the moment the mute
                # lifts rather than being silently skipped forever.
                # Twice-daily reminder: the fast schedule is used up, or the
                # site is acknowledged. Never inside the 5-minute debounce, never
                # muted, and measured from the later of the last message and the
                # acknowledgement, so acknowledging never triggers one at once.
                slow = step >= len(SCHEDULE_MINUTES) or site_id in acked
                if slow and not quiet and down_for >= timedelta(minutes=SCHEDULE_MINUTES[0]):
                    since = max(d for d in (episode["down_alert_sent_at"], acked_at.get(site_id), episode["opened_at"]) if d)
                    if alert_settings.daily_slot_due(since, now):
                        daily_reminders.append({
                            "site_id": site_id, "episode_id": episode["id"], "name": info["name"],
                            "sessions_at_drop": sessions_at_drop,
                            "opened_at_eat": episode["opened_at"] + timedelta(hours=3), "downtime": down_for,
                        })
                    continue

                if (step < len(SCHEDULE_MINUTES) and down_for >= timedelta(minutes=SCHEDULE_MINUTES[step])
                        and site_id not in acked and not quiet):
                    # Checkpoints already crossed. Normally step + 1; larger
                    # when the site sat muted past several of them, in which
                    # case this one send covers them all.
                    next_step = sum(1 for m in SCHEDULE_MINUTES if down_for >= timedelta(minutes=m))
                    pending_down.append({
                        "site_id": site_id, "episode_id": episode["id"], "name": info["name"],
                        "sessions_at_drop": sessions_at_drop,
                        "opened_at_eat": episode["opened_at"] + timedelta(hours=3),
                        "step": step, "next_step": next_step, "downtime": down_for,
                        # The "just went down" wording only fits a send that
                        # is on time; a late one is a reminder with a duration.
                        "first_alert": step == 0 and next_step == 1,
                    })

            elif st and st["state"] == "online" and episode is not None:
                cur.execute(
                    "UPDATE site_alert_episodes SET resolved_at = %s WHERE id = %s",
                    (st["since"], episode["id"]),
                )
                should_notify = episode["down_alert_sent_at"] is not None or episode["state"] == "flapping"
                last_message = episode["down_alert_sent_at"] or episode["opened_at"]
                if should_notify and onu_alerts.site_outage_was_los(cur, site_id, last_message, st["since"]):
                    should_notify = False      # the LOS "signal back" message closes it
                if should_notify and not quiet:
                    downtime = st["since"] - episode["opened_at"]
                    title = f"{info['name']} is back online"
                    message = _recovery_message(t, info["name"], downtime)
                    _deliver(cur, episode["id"], site_id, "recovered", title, message, recipients)
                    cur.execute(
                        "UPDATE site_alert_episodes SET recovery_alert_sent_at = now() WHERE id = %s",
                        (episode["id"],),
                    )

        if pending_down:
            if len(currently_down) >= BUNDLE_MIN_SITES:
                # Bundled send — see BUNDLING. Content reflects EVERY site
                # currently down, not only the ones in pending_down (whose
                # own clock happened to fire this pass); only pending_down's
                # episodes get their clock advanced below, so a site that's
                # in the message purely because it's still down keeps its
                # own schedule untouched. One message this pass regardless
                # of how many sites in pending_down triggered it — never N
                # near-identical texts for one bundled moment.
                all_down = list(currently_down.values())
                assignments = _battery_recommendations(cur, [
                    {"site_id": s["site_id"], "sessions_at_drop": s["sessions_at_drop"]} for s in all_down
                ])
                ranked = sorted(all_down, key=lambda s: assignments[s["site_id"]]["rank"])
                message = _bundle_message(t, [(s["name"], assignments[s["site_id"]]["battery"]) for s in ranked])
                for p in pending_down:
                    cur.execute(
                        """
                        UPDATE site_alert_episodes
                        SET down_alert_sent_at = now(), escalation_step = %s, mass_event = true
                        WHERE id = %s
                        """,
                        (p["next_step"], p["episode_id"]),
                    )
                _deliver_bundle(cur, all_down, message, recipients)
            else:
                # Solo path — only one site can be in pending_down here,
                # since currently_down (which pending_down is always a
                # subset of) has fewer than BUNDLE_MIN_SITES sites in it.
                # Battery recommendation (Task 3) goes on the send that
                # covers the 15-minute checkpoint (step 1) — normally that
                # checkpoint's own send, or the catch-up send if the site
                # was muted when it came due.
                step1_sites = [p for p in pending_down if p["step"] <= 1 < p["next_step"]]
                battery_assignments = _battery_recommendations(cur, [
                    {"site_id": p["site_id"], "sessions_at_drop": p["sessions_at_drop"]} for p in step1_sites
                ])
                for p in pending_down:
                    title = f"{p['name']} is down" if p["first_alert"] else f"{p['name']} still down"
                    battery_recommended, battery_none = _battery_slots(t, battery_assignments.get(p["site_id"]))
                    message = _down_message(t, p["name"], p["sessions_at_drop"], p["opened_at_eat"],
                                             0 if p["first_alert"] else max(p["step"], 1), p["downtime"],
                                             battery_recommended, battery_none)
                    cur.execute(
                        """
                        UPDATE site_alert_episodes
                        SET down_alert_sent_at = now(), escalation_step = %s
                        WHERE id = %s
                        """,
                        (p["next_step"], p["episode_id"]),
                    )
                    _deliver(cur, p["episode_id"], p["site_id"], "down", title, message, recipients)

        for d in daily_reminders:
            message = _down_message(t, d["name"], d["sessions_at_drop"], d["opened_at_eat"], 1, d["downtime"])
            cur.execute("UPDATE site_alert_episodes SET down_alert_sent_at = now() WHERE id = %s", (d["episode_id"],))
            _deliver(cur, d["episode_id"], d["site_id"], "down", f"{d['name']} still down", message, recipients)

        conn.commit()
