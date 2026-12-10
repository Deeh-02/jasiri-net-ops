"""The CCR2004's PPPoE logins, through RouterOS's REST API (Hotspot Logins >
PPPoE logins; owner's call 2026-12-04, leaving FreeISPRadius), and the one
file the Lipa10WIFI login page reads from Ops (System > Configs > Splash Page).

PPPoE and that one file ONLY. RouterOS can't limit a login to /ppp (a write
login can change anything on the router), so this module is the limit: every
call goes through _call(), which refuses any method and path not in ALLOWED.
Secrets are read, created, edited and deleted; active sessions are read and
disconnected; profiles are only read. In /file, only PORTAL_FILE is ever
looked up, created or rewritten (write_portal_file checks the name).

Settings (Render environment, never in the repo):
  PPP_ROUTER_URL           e.g. https://102.204.196.154:18443 (the CCR2116's
                           public IP, forwarded to the CCR2004's www-ssl)
  PPP_ROUTER_USER          the router user made for Ops
  PPP_ROUTER_PASSWORD
  PPP_ROUTER_CERT_SHA256   the router certificate's SHA-256 fingerprint. The
                           certificate is self-signed, so this pin is what
                           proves Ops is talking to the CCR2004 and not
                           handing the router password to someone else.
                           Required: without it nothing is sent.
"""
import logging
import os
import re
import warnings

import requests
import urllib3
from requests.adapters import HTTPAdapter

ROUTER_NAME = "CCR2004"
log = logging.getLogger(__name__)
TIMEOUT = (5, 15)                    # connect, read (seconds)

# (method, path under /rest/) — nothing else is ever sent.
_ID = r"\*[0-9A-Fa-f]+"
# File .ids on RouterOS 7.24 aren't hex: the CCR2004 printed
# **3LEEUibAIhStcBK867ECFAjSte5a49JmyBhccRi for hotspot-new/content.json.
# One or two stars, then letters and digits only (no "/", "." or "?", so the
# path can't climb out of file/).
_FILE_ID = r"\*{1,2}[0-9A-Za-z]{1,64}"
ALLOWED = (
    ("GET", re.compile(r"ppp/(secret|active|profile)")),
    ("PUT", re.compile(r"ppp/secret")),
    ("PATCH", re.compile(rf"ppp/secret/{_ID}")),
    ("DELETE", re.compile(rf"ppp/(secret|active)/{_ID}")),
    ("GET", re.compile(r"file")),
    ("PUT", re.compile(r"file")),
    ("PATCH", re.compile(rf"file/{_FILE_ID}")),
)
# The login page's content file (System > Configs > Splash Page). The only file Ops
# touches.
PORTAL_FILE = "hotspot-new/content.json"
# The secret fields Ops may set. Anything else (routes, local-address, ...)
# stays as it is on the router.
SETTABLE = {"name", "password", "profile", "service", "disabled", "comment"}


class PppRouterNotSetUp(Exception):
    """A PPP_ROUTER_* setting is missing."""


class PppRouterError(Exception):
    """The router refused, or couldn't be reached. str() is a plain sentence."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NotAllowed(Exception):
    """A call outside the PPPoE allow-list. A bug, never a user error."""


def allowed(method, path):
    return any(m == method and pattern.fullmatch(path) for m, pattern in ALLOWED)


def _settings():
    names = ("PPP_ROUTER_URL", "PPP_ROUTER_USER", "PPP_ROUTER_PASSWORD", "PPP_ROUTER_CERT_SHA256")
    values = {name: (os.environ.get(name) or "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise PppRouterNotSetUp(", ".join(missing))
    fingerprint = re.sub(r"[^0-9a-f]", "", values["PPP_ROUTER_CERT_SHA256"].lower())
    if len(fingerprint) != 64:
        raise PppRouterNotSetUp("PPP_ROUTER_CERT_SHA256 (must be a SHA-256 fingerprint: 64 hex digits)")
    return values["PPP_ROUTER_URL"].rstrip("/"), values["PPP_ROUTER_USER"], values["PPP_ROUTER_PASSWORD"], fingerprint


def configured():
    try:
        _settings()
        return True
    except PppRouterNotSetUp:
        return False


class _PinnedAdapter(HTTPAdapter):
    """Accepts the router's self-signed certificate only if its SHA-256
    fingerprint is the pinned one (urllib3 checks it on every connection)."""

    def __init__(self, fingerprint, **kwargs):
        self._fingerprint = fingerprint
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["assert_fingerprint"] = self._fingerprint
        return super().init_poolmanager(*args, **kwargs)


def _session(fingerprint):
    session = requests.Session()
    session.mount("https://", _PinnedAdapter(fingerprint))
    return session


def _call(method, path, body=None, params=None):
    if not allowed(method, path):
        raise NotAllowed(f"{method} {path}")
    if method in ("PUT", "PATCH") and path.split("/")[0] == "file" and not _portal_file_body(method, body):
        raise NotAllowed(f"{method} {path} with fields {sorted(body or {})}")
    base, user, password, fingerprint = _settings()
    if not base.startswith("https://"):
        raise PppRouterNotSetUp("PPP_ROUTER_URL (must start with https://)")
    try:
        with warnings.catch_warnings():
            # verify=False: the certificate is self-signed; the fingerprint pin
            # above is the check instead, and it is stricter than a CA.
            warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
            response = _session(fingerprint).request(
                method, f"{base}/rest/{path}", json=body, params=params, auth=(user, password),
                timeout=TIMEOUT, verify=False)
    except requests.exceptions.SSLError as e:
        raise PppRouterError(tls_problem(e, fingerprint))
    except requests.exceptions.RequestException:
        raise PppRouterError(f"Can't reach the {ROUTER_NAME}. Check it's up and the port forward on the CCR2116.")
    if response.status_code == 401:
        raise PppRouterError(f"The {ROUTER_NAME} refused Ops's login (PPP_ROUTER_USER / PPP_ROUTER_PASSWORD).", 401)
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail") or response.json().get("message")
        except ValueError:
            detail = None
        raise PppRouterError(f"The {ROUTER_NAME} said: {detail or f'error {response.status_code}'}", response.status_code)
    return response.json() if response.content else None


def tls_problem(error, pinned):
    """A plain sentence for a failed HTTPS connection. A fingerprint mismatch
    names the fingerprint the router presented (public, safe to show), so it
    can be compared with /certificate print on the router."""
    text = str(error)
    log.warning("ppp router: HTTPS to the %s failed: %s", ROUTER_NAME, text)
    match = re.search(r'got "?([0-9a-fA-F:]{64,95})', text)
    if match:
        got = re.sub(r"[^0-9a-f]", "", match.group(1).lower())
        return (f"The router's certificate isn't the pinned one, so nothing was sent. It presented {got}; "
                f"PPP_ROUTER_CERT_SHA256 is {pinned}.")
    reason = re.sub(r"\s+", " ", text)[-160:]
    return f"Couldn't make a secure connection to the {ROUTER_NAME}, so nothing was sent ({reason})."


# ---- What Ops does ----

def secrets(with_passwords=False):
    fields = ".id,name,profile,service,disabled,comment,last-logged-out,last-caller-id"
    return _call("GET", "ppp/secret", params={".proplist": fields + (",password" if with_passwords else "")}) or []


def secret_password(secret_id):
    for secret in _call("GET", "ppp/secret", params={".proplist": ".id,name,password"}) or []:
        if secret.get(".id") == secret_id:
            return secret
    return None


def active():
    return _call("GET", "ppp/active", params={".proplist": ".id,name,service,address,uptime,caller-id,radius"}) or []


def profiles():
    return [p.get("name") for p in (_call("GET", "ppp/profile", params={".proplist": "name"}) or []) if p.get("name")]


def create_secret(fields):
    _check_fields(fields)
    return _call("PUT", "ppp/secret", body=fields)


def update_secret(secret_id, fields):
    _check_fields(fields)
    return _call("PATCH", f"ppp/secret/{secret_id}", body=fields)


def delete_secret(secret_id):
    return _call("DELETE", f"ppp/secret/{secret_id}")


def disconnect(active_id):
    return _call("DELETE", f"ppp/active/{active_id}")


def _check_fields(fields):
    unknown = set(fields) - SETTABLE
    if unknown:
        raise NotAllowed(f"secret fields {sorted(unknown)}")


def _portal_file_body(method, body):
    """A file write may only set the contents of PORTAL_FILE: PUT names it,
    PATCH carries nothing but contents (its .id comes from looking up that
    exact name, in write_portal_file)."""
    body = body or {}
    if method == "PUT":
        return set(body) == {"name", "contents"} and body["name"] == PORTAL_FILE
    return set(body) == {"contents"}


def write_portal_file(contents):
    """Puts `contents` into PORTAL_FILE: rewrites it if it's there, creates
    it if not. Returns "updated" or "created"."""
    found = _call("GET", "file", params={"name": PORTAL_FILE, ".proplist": ".id,name"}) or []
    found = [f for f in found if f.get("name") == PORTAL_FILE and f.get(".id")]
    if len(found) > 1:
        raise PppRouterError(f"The {ROUTER_NAME} has {len(found)} files named {PORTAL_FILE}; not sure which to write.")
    if found:
        _call("PATCH", f"file/{found[0]['.id']}", body={"contents": contents})
        return "updated"
    _call("PUT", "file", body={"name": PORTAL_FILE, "contents": contents})
    return "created"
