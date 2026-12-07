# CLAUDE.md — JASIRI NET OPS

Read at the start of every new session. Not re-read mid-session — instruction
changes only take effect in a fresh session.

## Stack
- **Backend:** FastAPI (Python), served by Uvicorn. No ORM — raw SQL via
  `psycopg2`, one connection opened/closed per function call. JWT auth
  (`python-jose`), passwords hashed with `passlib`/bcrypt.
- **Frontend:** plain HTML/CSS/JS. ES modules for isolation, no framework,
  no build step or bundler — served directly as static files.
- **Database:** PostgreSQL. Supabase in production, a local Postgres
  instance for dev — picked at runtime by whether `DATABASE_URL` is set
  (`db/connection.py`).
- **Hosting:** Render (backend), Supabase (DB).

Local credentials live in `.env` (gitignored, never committed): holds
`DEEPSEEK_API_KEY` (the app's admin assistant, `db/deepseek.py`, and
DELEGATION.md's `ask_deepseek.py`), `DATABASE_URL`
(Supabase/prod Postgres — unset falls back to local dev Postgres, see
`db/connection.py`), and `GITHUB_TOKEN` (git push/gh auth). Never read,
print, or otherwise surface its contents in a session; never commit it or
its values anywhere, including in commit messages or PR text.
`.env.example` lists every variable without values. Git pushes use the
GitHub CLI's saved login (`gh auth setup-git`), not the `.env` token — a
stale `GITHUB_TOKEN` loaded into a terminal overrides it and fails.

See ARCHITECTURE.md for the reasoning behind these choices, including a
note that `schema.sql` is currently stale relative to the live DB.

## Directory structure
```
main.py              # creates the app, mounts /static, registers routers, serves "/"
migrations/           # numbered .sql scripts, run by hand — no migration framework
tests/                 # unittest, stdlib only, no DB — the revenue report's pure rules and the
                        # admin assistant (DeepSeek and the DB faked);
                        # run: python -m unittest discover -s tests -t .
routers/              # one file per domain: auth, permissions, sites, batteries, users, inventory,
                        # monitoring, notifications, customers, chat (the admin assistant),
                        # network (CCR2116 page + its router ingest),
                        # activity (Technical Activity Log: submit, reports, overview),
                        # finance (Phase 7: one router over db/finance_*.py files)
network_health/        # Network Health, its own domain in one folder (router, service, store,
                        # rules, alerts, messages, feed, config). Imports only auth/permissions,
                        # db.connection and db.alert_channels.send_sms (enforced by
                        # tests/test_network_health_isolation.py); fed by the Frankfurt shipper
                        # (docs/network-health-ingest-contract.md)
router/               # RouterOS scripts — pasted by a HUMAN, never run by an agent; the
                        # CCR2116 ones are linted by tests/test_router_scripts.py
tools/, docs/          # render_router_script.py, assistant_eval.py, finance_ai_eval.py; network-monitor-runbook.md
db/                    # connection.py (shared) + one file per domain — EXCEPT inventory,
                        # which is one router (routers/inventory.py) over several files
                        # (inventory_locations.py, inventory_categories.py, inventory_items.py,
                        # inventory_transactions.py, inventory_reports.py), split by concern
                        # since the domain covers six tables — still one domain either way
static/
  index.html            # SPA shell — login screen, topbar, nav, view mount points
  views/                 # one HTML fragment per view, fetched + injected at startup
  js/
    common.js              # shared state, fragment loader, cmdk, app-shown registry
    app.js                  # bootstrap — the only file that imports every view module
    chat.js                 # the admin assistant widget — not a view: builds its own DOM on
                             # every page, imports only from common.js
    <view>.js               # one ES module per view, imports only from common.js —
                             # EXCEPT dashboard.js <-> movements.js, which import from
                             # each other directly: both are the same "batteries"
                             # domain (see ARCHITECTURE.md), just split across files —
                             # ALSO EXCEPT inventory.js / stock.js /
                             # inventory-manage.js / inventory-log.js /
                             # issue-materials.js / return-materials.js /
                             # inventory-reports.js, which all import from
                             # inventory-common.js, a shared domain module
                             # (not a pairwise cross-import — see
                             # ARCHITECTURE.md).
                             # ALSO EXCEPT the five finance-*.js pages, which
                             # import from finance-common.js (tiles, cards,
                             # charts, the hover label, remembered reports),
                             # the same kind of shared domain module;
                             # finance-income.js also imports
                             # finance-hotspot.js, the Revenue Overview
                             # graphs shown on its Hotspot view, and
                             # finance-pppoe.js, the recharge upload on its
                             # PPPoE view (sections of that one page, each
                             # kept in its own file).
                             # inventory-manage.js is Categories-only —
                             # Locations has no management screen any more.
                             # inventory.js (Items) and stock.js (Stock) now
                             # render almost the same SKU-aggregate row
                             # (Qty/Cost/Value) — Items has View/Edit/Delete
                             # plus a Location column + Add Item's header
                             # button; Stock is View-only plus Status/
                             # Custody filters + Issue/Return's header
                             # buttons. View is a single shared
                             # implementation in inventory-common.js, called
                             # from both — Edit/Delete stay Items-only — see
                             # ARCHITECTURE.md's Items/Stock split
  css/
    common.css              # shared chrome/framework (topbar, nav, modals, tables)
    <view>.css               # one file per view
schema.sql            # STALE — see ARCHITECTURE.md's Schema choices section
architecture.md, design.md, phase.md, rules.md, delegation.md, claude.md
readme.md, changelog.md, treeview.md   # project-facing docs, not governance docs —
                                         # see each file's own header for what it's for
ask_deepseek.py        # DeepSeek delegation script (see DELEGATION.md)
```
Domain boundary is `auth` / `permissions` / `sites` / `batteries` (includes
movements) / `users` / `inventory`, both backend and frontend. The admin
assistant (`routers/chat.py`, `db/assistant_tools.py`, `db/agent.py`, `db/deepseek.py`)
owns no tables: its tools only call other domains' existing read
functions, the same way any other cross-domain read is allowed. See
ARCHITECTURE.md's Integration approach for how they're allowed to talk to
each other.

## Hard rules
- One branch per phase. The phase branch (e.g. `phase-0-separate`) is
  created once, at the start of the phase — that single branch creation is
  what satisfies "branch before any change" for everything that happens
  within the phase. Individual tasks inside a phase — a router split, a
  CSS fix, a DeepSeek delegation — do NOT get their own sub-branches; they
  all land inside the same phase branch, which merges once at phase end.
- Never touch files outside the current phase's declared scope (see PHASES.md).
- Edit in place rather than full-file rewrites, where the file already exists
  and the change is incremental.
- One shared permission-check function, used everywhere. Never duplicate
  permission logic per-domain.
- No cross-file naming collisions — this includes CSS classes and JS scope,
  not just file/module names.
- Before any schema or infra change: stop and show the owner what the
  change is and what could go wrong if it's wrong. Wait for approval
  before proceeding — same mechanics as the delegation checkpoint in
  DELEGATION.md. If unattended when this triggers: STOP AND WAIT, same
  default as delegation. Don't proceed on your own judgment and don't
  silently skip the change either.
- Ask before marking a phase complete, even if PHASES.md's "done when"
  criteria look met to you. When Phase 0 specifically is confirmed
  complete, that's also the trigger to fill in the Stack and Directory
  structure placeholders above — don't leave them stale once they're no
  longer true.
- See RULES.md for code quality standards — every file written or edited
  should meet that bar, not just pass tests. This applies to DeepSeek's
  output too, not only Claude's own — see the delegation section below for
  how RULES.md gets enforced on delegated code.

## Phase discipline
Check PHASES.md before starting any work. If a request doesn't match the
current phase's declared scope, say so and ask rather than doing it anyway.
Update PHASES.md only on the owner's confirmation that a phase's "done when"
criteria are met.

## Model
Default to Sonnet for most work. This isn't self-enforcing — a text file
can't force a model switch mid-session, so don't rely on remembering it as
a standalone rule. Instead, it's tied to moments that already stop and
interrupt the flow: the delegation checkpoint, the schema/infra risk flag,
and anything on the "never delegate" list. Every time one of those fires,
state which model you're currently on as part of that stop, and switch to
Opus (`/model opus`) if you're not already on it before actually doing the
judgment work. This makes a missed switch visible to the owner even if you
forget — they'll see "Sonnet" stated at a checkpoint and can catch it.
Switch back to Sonnet (`/model sonnet`) once past that point.

## Delegation to DeepSeek
See DELEGATION.md for the full policy — status, cost model, what's safe to
delegate, verification, and the confirmation checkpoint. Not repeated here
so this file stays small; DELEGATION.md is the one you actually read
before delegating anything.

## Context hygiene
Flag it — don't wait to be asked — when a task involves many rounds
of back-and-forth (repeated debugging on the same issue, several
screenshots exchanged, going in circles on one bug): suggest
`/compact` once that sub-task actually wraps up. Suggest `/clear`
when switching to a genuinely different task or phase. This is a
suggestion, not a blocking checkpoint — keep working normally if
there's no response, just flag it again at the next natural
opportunity (e.g. next sub-task boundary).