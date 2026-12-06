# To do later

Ideas looked at and parked on purpose. Each says why it waited and what to
check before picking it up.

## Welcome SMS on first login (router-reported hotspot logins)

**Parked 2026-12-07.** The owner said "we just need the expiry". The Pass activated
message (SMS Templates > Hotspot subscribers) already texts the pass and its
end time. It works off the purchases the ops-heartbeat already reports, about
1 to 6 minutes after purchase. No router change was needed.

**The brief.** A new script on the CCR2004, run every 15 s, would post new
`/ip hotspot active` entries (by `.id`) to a new `POST /monitoring/sessions`
endpoint. Ops would text once per purchase, keyed on (username, Exp:) and
falling back to (username, profile, EAT date) when Exp: is missing. The
brief also asks for a dry-run sender, retries, a per-number limit, an area
filter and a retention period.

**What it would add over what we have:** a text about 15 s after login instead
of a few minutes, and the login method and address of each session.

**Before building it:**
- Rotate the ingest token first. The brief says the current one was exposed
  in a chat. Change it in Render's env and in the router's ops-heartbeat
  CONFIGURE block.
- Measure the volume first. Cookie and mac-cookie logins repeat every time
  a phone wakes or comes back into range, so new sessions far outnumber
  purchases. At most 5,760 posts a day: that is the number of 15 s runs,
  not a measured figure. Install the script with posting off, have it log
  only how many new sessions each run sees, and read the router log for an
  hour or so.
- Keep database writes to about one per purchase, not one per login. Ops
  should check "already texted this purchase?" through the
  `uq_subscriber_messages_once` index and drop reconnects without writing.
  The Supabase free tier ran out of disk IO on 30 Nov.
- Name the script something other than `ops-sessions`. That name is already
  `router/ops-sessions.rsc`, the CCR2116 PPPoE list.
- Exp: in the user comment is already Nairobi time (checked over 6,057
  purchases), even though the router clock is UTC+4. Convert only the
  router's own timestamps (`router_ts`) with `gmt_offset`, never Exp:.
- Switch Pass activated off when this goes live, or customers get two
  texts.
- Sender: texts go from the current HostPinnacle sender ID for now. Change
  it to LIPA10WIFI once that registration clears.
