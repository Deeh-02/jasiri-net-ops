"""Rebuilds the access network's state from the stored readings.

The ONT / PPPoE state only moves forward: a reading older than an ONT's (or
a router's) last one is stored but not judged. So when the shipper is
rewound AFTER live readings have already arrived, the replayed history is
stored (and its light counted in nh_ont_hourly) but makes no events. This
replays every stored `ont` and `ppp` reading, oldest first, one 5-minute
poll at a time, exactly as ingest would have judged them:

  1. empties nh_onts, nh_ppp_sessions and nh_access_events, and the access
     rules' state and incidents (nh_rule_state / nh_incidents rows of
     rules.ACCESS_RULES only; nothing else is touched);
  2. judges the readings poll by poll (incidents open and close at their
     own times; any SMS row is logged as "old reading (backfill)", never sent).

nh_ont_hourly is left as it is (it counts every stored reading already).
Raw `ont` readings are kept KEEP_ONT_DAYS: history older than that is gone
and can't be replayed. One transaction, under the evaluation lock (a live
ingest waits for it). Run:

    venv/bin/python -m network_health.rebuild            # shows what it would do
    venv/bin/python -m network_health.rebuild --apply
"""
import sys

from network_health import rules, service, store

POLL_SECONDS = 300


def access_readings(cur):
    cur.execute("""SELECT ts, kind, ont, ppp FROM nh_readings
                   WHERE (kind = 'ont' AND ont IS NOT NULL) OR (kind = 'ppp' AND ppp IS NOT NULL) ORDER BY ts""")
    return [{"ts": r[0], "kind": r[1], "ont": r[2], "ppp": r[3]} for r in cur.fetchall()]


def polls(readings):
    """Readings -> lists of one 5-minute window each, oldest first."""
    chunks = {}
    for reading in readings:
        epoch = int(reading["ts"].timestamp())
        chunks.setdefault(epoch - epoch % POLL_SECONDS, []).append(reading)
    return [chunks[key] for key in sorted(chunks)]


def rebuild(apply=False, out=print):
    now = store.now_utc()
    # Run by hand: replays every stored reading, so well past the usual 15 s.
    with store.transaction(time_limit_seconds=1800) as cur:
        store.lock_evaluation(cur)
        readings = access_readings(cur)
        cur.execute("SELECT count(*) FROM nh_incidents WHERE rule = ANY(%s)", (list(rules.ACCESS_RULES),))
        incidents = cur.fetchone()[0]
        out(f"{len(readings)} ont/ppp readings to replay"
            + (f", {readings[0]['ts']} to {readings[-1]['ts']}" if readings else "")
            + f"; {incidents} access incident(s) to replace")
        if not apply:
            out("dry run: nothing changed (add --apply)")
            return None
        cur.execute("DELETE FROM nh_access_events")
        cur.execute("DELETE FROM nh_onts")
        cur.execute("DELETE FROM nh_ppp_sessions")
        cur.execute("DELETE FROM nh_rule_state WHERE rule = ANY(%s)", (list(rules.ACCESS_RULES),))
        cur.execute("DELETE FROM nh_incidents WHERE rule = ANY(%s)", (list(rules.ACCESS_RULES),))
        service._light_checked_hour = None
        logged = 0
        for chunk in polls(readings):
            run = service.Evaluation(cur, now)
            run.judge_readings(chunk)
            run.judge_access()
            to_send = run.finish()
            if to_send:                 # can't happen: every reading here is old
                raise RuntimeError("a replayed reading planned an SMS; nothing was changed")
            logged += len(run.events)
        # The newest poll is judged by the next live ingest, as usual.
        cur.execute("SELECT kind, count(*) FROM nh_access_events GROUP BY 1 ORDER BY 1")
        events = dict(cur.fetchall())
        cur.execute("SELECT count(*), count(*) FILTER (WHERE ended_at IS NULL) FROM nh_incidents WHERE rule = ANY(%s)",
                    (list(rules.ACCESS_RULES),))
        total, still_open = cur.fetchone()
        out(f"replayed: events {events}; access incidents {total} ({still_open} still open); "
            f"{logged} fire/clear event(s), none texted")
        return {"events": events, "incidents": total, "open": still_open}


if __name__ == "__main__":
    rebuild(apply="--apply" in sys.argv[1:])
