"""The one place this app talks to DeepSeek at runtime (ask_deepseek.py is a
separate developer tool, not part of the app). Used by the admin assistant
(routers/chat.py).

Configured from the environment, read at call time so a missing key never
stops the app from starting — it only means features that need the model
show as unavailable:

  DEEPSEEK_API_KEY   required for any call; never logged, never sent to a browser
  DEEPSEEK_BASE_URL  default https://api.deepseek.com
  DEEPSEEK_MODEL     default deepseek-v4-pro (the model ask_deepseek.py already
                     uses successfully); change it here if DeepSeek renames it

Failures are raised as DeepSeekError with a message that is safe to log and
to show: it names the kind of failure, never the upstream response body,
the URL's query or the key.
"""
import json
import logging
import os

import requests

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-v4-pro"


class DeepSeekError(Exception):
    """The call failed. `kind` is one of: not_configured, timeout, network,
    rate_limited, auth, upstream, bad_response."""

    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def is_configured():
    return bool(os.environ.get("DEEPSEEK_API_KEY"))


def _post(url, body, api_key, timeout_seconds, stream=False):
    """One HTTP attempt. Returns the response, or raises DeepSeekError for a
    timeout / network failure."""
    try:
        return requests.post(url, json=body, timeout=timeout_seconds, stream=stream,
                             headers={"Authorization": f"Bearer {api_key}"})
    except requests.Timeout:
        raise DeepSeekError("timeout")
    except requests.RequestException:
        raise DeepSeekError("network")


def _raise_for_status(res):
    """A refused or failed request as a DeepSeekError (the body is never logged)."""
    if res.status_code == 429:
        raise DeepSeekError("rate_limited")
    if res.status_code in (401, 402, 403):
        # Bad key or no balance: the owner has to fix it, so log it loudly
        # (status only — the body is never logged).
        log.error("DeepSeek refused the request (HTTP %s) - check DEEPSEEK_API_KEY and the account balance",
                  res.status_code)
        raise DeepSeekError("auth")
    if res.status_code >= 400:
        log.error("DeepSeek answered HTTP %s", res.status_code)
        raise DeepSeekError("upstream")


def _request(messages, tools, max_tokens):
    """The API key, address and request body shared by chat() and chat_stream()."""
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise DeepSeekError("not_configured")
    url = os.environ.get("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL).rstrip("/") + "/chat/completions"
    body = {
        "model": os.environ.get("DEEPSEEK_MODEL", DEFAULT_MODEL),
        "messages": messages,
        # 0: answers about money should be the same every time, not creative.
        "temperature": 0,
        "max_tokens": max_tokens,
        # Same setting ask_deepseek.py uses: DeepSeek defaults to slow,
        # costlier "thinking" mode, which short answers don't need.
        "thinking": {"type": "disabled"},
    }
    if tools:
        body["tools"] = tools
    return api_key, url, body


def chat(messages, tools=None, timeout_seconds=30, max_tokens=900, json_output=False):
    """One chat completion. Returns the reply message as a dict: 'content'
    (text, may be empty) and, when the model wants data, 'tool_calls'.
    json_output asks DeepSeek for a JSON object reply (the prompt must say
    "json"); the Finance expense suggestions use it.
    A network blip or a DeepSeek 5xx is retried once; nothing else is."""
    api_key, url, body = _request(messages, tools, max_tokens)
    if json_output:
        body["response_format"] = {"type": "json_object"}

    for attempt in (1, 2):
        try:
            res = _post(url, body, api_key, timeout_seconds)
        except DeepSeekError as e:
            if attempt == 2 or e.kind == "timeout":
                raise  # a second 30-second wait is worse than an error
            continue
        if res.status_code >= 500 and attempt == 1:
            continue
        break

    _raise_for_status(res)
    try:
        message = res.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise DeepSeekError("bad_response")
    if not isinstance(message, dict):
        raise DeepSeekError("bad_response")
    return message


def chat_stream(messages, on_text, tools=None, timeout_seconds=30, max_tokens=900):
    """Like chat(), but the reply's text is passed to on_text(piece) as DeepSeek
    writes it, so the assistant can show an answer word by word (2026-12-12).
    Returns the whole reply message, the same shape chat() returns. If the model
    asks for lookups instead, their pieces are put together and returned as
    'tool_calls' (any text it wrote first was still passed to on_text).
    timeout_seconds is the longest wait for the next piece, not for the whole
    reply. A failure before anything arrives is retried once, as in chat();
    once text has started it can't be retried, so it raises."""
    api_key, url, body = _request(messages, tools, max_tokens)
    body["stream"] = True

    for attempt in (1, 2):
        try:
            res = _post(url, body, api_key, timeout_seconds, stream=True)
        except DeepSeekError as e:
            if attempt == 2 or e.kind == "timeout":
                raise
            continue
        if res.status_code >= 500 and attempt == 1:
            res.close()
            continue
        break

    try:
        _raise_for_status(res)
        text, calls = [], {}
        for line in res.iter_lines(decode_unicode=True):
            # Server-sent events: "data: {json}" lines, then "data: [DONE]".
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                delta = json.loads(data)["choices"][0].get("delta") or {}
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                raise DeepSeekError("bad_response")
            piece = delta.get("content")
            if piece:
                text.append(piece)
                on_text(piece)
            for call in delta.get("tool_calls") or []:
                # A lookup arrives in pieces too: its id and name first, then
                # its arguments a few characters at a time, keyed by index.
                slot = calls.setdefault(call.get("index", 0), {"id": None, "type": "function",
                                                               "function": {"name": "", "arguments": ""}})
                if call.get("id"):
                    slot["id"] = call["id"]
                function = call.get("function") or {}
                slot["function"]["name"] += function.get("name") or ""
                slot["function"]["arguments"] += function.get("arguments") or ""
    except requests.Timeout:
        raise DeepSeekError("timeout")
    except requests.RequestException:
        raise DeepSeekError("network")
    finally:
        res.close()
    message = {"role": "assistant", "content": "".join(text)}
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    return message
