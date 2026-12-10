import logging

import psycopg2
import psycopg2.errors
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

from db.connection import DatabaseBusy

from routers import auth, permissions, sites, batteries, users, inventory, monitoring, notifications, customers, chat, network, olt, activity, home, finance
from routers import ppp_logins, portal
from network_health import router as network_health

app = FastAPI()


@app.middleware("http")
async def no_cache_static(request, call_next):
    # Browsers were holding onto old dashboard.js/dashboard.css across
    # plain reloads during active development — no-cache forces a
    # revalidation request every time (still fast, StaticFiles' own
    # ETag/Last-Modified support returns a 304 when nothing changed) so an
    # edit shows up on the next normal refresh instead of needing Ctrl+Shift+R.
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# A busy or slow database answers 503 with a plain sentence the pages show,
# instead of a hang or a bare 500 (2026-12-04 outage; see db/connection.py).
log = logging.getLogger("main")


@app.exception_handler(DatabaseBusy)
def database_busy(request, exc):
    return JSONResponse(status_code=503, content={"detail": "The database is busy right now. Try again in a moment."})


@app.exception_handler(psycopg2.OperationalError)
def database_unavailable(request, exc):
    if isinstance(exc, psycopg2.errors.QueryCanceled):
        log.warning("query stopped by the time limit: %s %s", request.method, request.url.path)
        detail = "That took too long and was stopped. Try again in a moment."
    else:
        log.error("database unreachable: %s %s: %s", request.method, request.url.path, str(exc).strip())
        detail = "The database can't be reached right now. Try again in a moment."
    return JSONResponse(status_code=503, content={"detail": detail})


app.mount("/static", StaticFiles(directory="static"), name="static")

app.include_router(auth.router)
app.include_router(permissions.router)
app.include_router(sites.router)
app.include_router(batteries.router)
app.include_router(users.router)
app.include_router(inventory.router)
app.include_router(monitoring.router)
app.include_router(notifications.router)
app.include_router(customers.router)
app.include_router(chat.router)
app.include_router(network.router)
app.include_router(olt.router)
app.include_router(activity.router)
app.include_router(home.router)
app.include_router(finance.router)
app.include_router(ppp_logins.router)
app.include_router(portal.router)
app.include_router(network_health.router)

@app.get("/")
def serve_dashboard():
    return FileResponse("static/index.html")


# The service worker must be served from the site root to control every page
# (a worker under /static/ could only control /static/*), and the manifest
# gets its own media type. no-cache so a new sw.js is picked up promptly.
@app.get("/sw.js")
def serve_service_worker():
    return FileResponse("static/sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
def serve_manifest():
    return FileResponse("static/manifest.webmanifest", media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})

# PHASES.md 4.8 — "External uptime monitor on an Ops health endpoint,
# alerting distinctly from a site-down alert." Deliberately unauthenticated
# (an external pinger like UptimeRobot/Better Uptime can't hold a JWT) and
# deliberately does nothing but prove the process is alive — no DB round
# trip, so it can't false-negative on a slow Supabase connection.
@app.get("/health")
def health():
    return {"ok": True}
