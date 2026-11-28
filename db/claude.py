"""The one place outside Network Health where this app talks to Claude
(Anthropic). Used by the Finance expense suggestions (db/finance_ai.py),
which fall back to DeepSeek (db/deepseek.py) whenever a call here fails.
Network Health keeps its own client in network_health/diagnose.py: that
folder may not import from db/ beyond the connection (see
tests/test_network_health_isolation.py), so the few lines that build the
client are repeated there on purpose.

Configured from the environment, read at call time so a missing key never
stops the app from starting:

  ANTHROPIC_API_KEY  required for any call; never logged, never sent to a browser

Failures are raised as ClaudeError with a `kind` that is safe to log and to
show: it names the kind of failure, never the upstream body or the key.
"""
import logging
import os
import ssl

import anthropic
import certifi

log = logging.getLogger(__name__)

# The expense suggestions: Sonnet at high effort (the owner's choice,
# 2026-11-28). Thinking is adaptive, the model's default.
FINANCE_MODEL = "claude-sonnet-5-5"
FINANCE_EFFORT = "high"


class ClaudeError(Exception):
    """The call failed. `kind` is one of: not_configured, auth, rate_limited,
    timeout, network, upstream, no_credit, refused, bad_response."""

    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def _api_key():
    # Stripped: a key pasted into Render with a newline at the end makes an
    # illegal header and every call fails.
    return (os.environ.get("ANTHROPIC_API_KEY") or "").strip()


def is_configured():
    return bool(_api_key())


def _client(timeout_seconds):
    """httpx2, the SDK's HTTP library, trusts the operating system's
    certificate store, which Render's Python may not be able to read (every
    call then fails as "couldn't reach"). certifi's bundle is used instead,
    as `requests` does everywhere else in this app. One retry only: when
    Claude is struggling, DeepSeek is the quicker way to an answer."""
    tls = ssl.create_default_context(cafile=certifi.where())
    return anthropic.Anthropic(api_key=_api_key(), timeout=timeout_seconds, max_retries=1,
                               http_client=anthropic.DefaultHttpxClient(verify=tls))


def ask_json(system, user_text, schema, timeout_seconds=90, max_tokens=16000):
    """One question whose answer must be JSON matching `schema` (the API
    enforces the shape). Returns the reply text, which is that JSON.
    Raises ClaudeError."""
    if not is_configured():
        raise ClaudeError("not_configured")
    try:
        message = _client(timeout_seconds).messages.create(
            model=FINANCE_MODEL, max_tokens=max_tokens, system=system,
            messages=[{"role": "user", "content": user_text}],
            output_config={"effort": FINANCE_EFFORT, "format": {"type": "json_schema", "schema": schema}},
        )
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        log.error("Claude refused the API key - check ANTHROPIC_API_KEY and the account's credit")
        raise ClaudeError("auth")
    except anthropic.RateLimitError:
        raise ClaudeError("rate_limited")
    except anthropic.APITimeoutError:
        raise ClaudeError("timeout")
    except anthropic.APIConnectionError:
        raise ClaudeError("network")
    except anthropic.APIStatusError as e:
        # An empty prepaid balance comes back as a plain 400, not an auth error.
        if e.status_code == 400 and "credit balance" in str(getattr(e, "message", "") or e).lower():
            log.error("Claude's account is out of credit - top it up in the Anthropic Console (Plans & Billing)")
            raise ClaudeError("no_credit")
        log.error("Claude answered HTTP %s", e.status_code)
        raise ClaudeError("upstream")

    usage = message.usage
    log.info("finance suggestions from %s: %s in, %s out, stop %s",
             message.model, usage.input_tokens, usage.output_tokens, message.stop_reason)
    if message.stop_reason == "refusal":
        raise ClaudeError("refused")
    # Cut off before the JSON was finished: what came back can't be parsed.
    if message.stop_reason == "max_tokens":
        raise ClaudeError("bad_response")
    text = next((block.text for block in message.content if block.type == "text"), None)
    if not text:
        raise ClaudeError("bad_response")
    return text
