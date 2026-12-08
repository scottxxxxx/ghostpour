"""Keep credentials that travel in a URL out of every log line.

httpx 0.28 logs every request URL at INFO ("HTTP Request: GET <url> ..."),
the root logger here is INFO, and Amazon's RVS URL carries the developer
shared secret in its path (qa-backend round 2 on #1293, 2026-12-08). httpx
stays at INFO on purpose: GP times the N-400 stream open from those journal
lines. So the secret is removed from the text instead, in two places
installed once at startup (app/main.py):

1. A LogRecord factory, for EVERY record from any logger and whatever
   handler formats it (uvicorn's access log and pytest's capture included):
   the message (format and args, redacted in place so the args keep their
   shape, which uvicorn's access formatter unpacks), and any exception or
   stack text, which it renders and redacts up front into `exc_text`, the
   field every formatter reuses. That covers our own inbound links that
   carry a token (`/unsubscribe?token=...`) too.

2. `redact()` over the finished line in app.main's formatter, for what the
   factory cannot see: values passed with `extra=`, which logging attaches
   after the factory runs.

Each pass is gated on a cheap substring check (`_MARKERS`) so records with
nothing URL-shaped skip the regexes.

Add a shape to `_PATTERNS` whenever a new outbound URL carries a key,
token or secret in its path or query, and its marker to `_MARKERS`.
"""
from __future__ import annotations

import logging
import re

REDACTED = "[REDACTED]"

# Every pattern below needs one of these substrings to match at all.
_MARKERS = ("developer/", "tokens/", "=")

_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    # Amazon RVS: /verifyReceiptId/developer/<secret>/user/<userId>/receiptId/<receiptId>
    (re.compile(r"(/developer/)[^/\s?#]+(/user/)[^/\s?#]+(/receiptId/)[^/\s?#\"']+"),
     r"\1" + REDACTED + r"\2" + REDACTED + r"\3" + REDACTED),
    # Google Play Developer API: .../purchases/.../tokens/<purchaseToken>[:acknowledge]
    (re.compile(r"(/tokens/)[^/\s?#:\"']+"), r"\1" + REDACTED),
    # Credentials in a query string, any host.
    (re.compile(r"([?&](?:key|api_key|apikey|access_token|token|secret|client_secret|"
                r"password|sig|signature)=)[^&\s#\"']+", re.IGNORECASE),
     r"\1" + REDACTED),
)


def _may_hold_secret(text: str) -> bool:
    return any(m in text for m in _MARKERS)


def redact(text: str) -> str:
    if not text or not _may_hold_secret(text):
        return text
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


_exc_renderer = logging.Formatter()


def _redact_message(record: logging.LogRecord) -> None:
    try:
        message = record.getMessage()
    except Exception:
        return
    if redact(message) == message:
        return
    # Redact the parts in place and keep the args' SHAPE: uvicorn's access
    # formatter unpacks record.args as a 5-tuple (client, method, full path,
    # http version, status), so flattening them to None lost every access
    # line that carried ?token= (/unsubscribe links).
    if isinstance(record.msg, str):
        record.msg = redact(record.msg)
    if isinstance(record.args, tuple):
        record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
    elif isinstance(record.args, dict):
        record.args = {k: (redact(v) if isinstance(v, str) else v)
                       for k, v in record.args.items()}
    try:
        still = record.getMessage()
    except Exception:
        still = message
    if redact(still) != still:
        # A secret inside a non-string arg (httpx passes an httpx.URL) or
        # split across format and args: flatten to the redacted message.
        record.msg, record.args = redact(still), None


def _redact_exception(record: logging.LogRecord) -> None:
    if record.exc_info and not record.exc_text:
        try:
            text = _exc_renderer.formatException(record.exc_info)
        except Exception:
            return
        cleaned = redact(text)
        if cleaned != text:
            # Formatters reuse exc_text when it is set, so the redacted
            # traceback is what every handler prints.
            record.exc_text = cleaned
    if record.stack_info:
        record.stack_info = redact(record.stack_info)


_installed = False


def install() -> None:
    """Idempotent. Wraps the LogRecord factory."""
    global _installed
    if _installed:
        return
    base_factory = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = base_factory(*args, **kwargs)
        _redact_message(record)
        _redact_exception(record)
        return record

    logging.setLogRecordFactory(factory)
    _installed = True
