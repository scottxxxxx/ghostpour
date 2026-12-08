"""Keep credentials that travel in a URL out of every log line.

Two layers, installed once at startup (app/main.py):

1. httpx and httpcore log at WARNING. httpx 0.28 logs every request URL at
   INFO ("HTTP Request: GET <url>"), and the root logger here is INFO, so
   every outbound URL reached the journal: CQ paths with user ids today,
   and Amazon's RVS URL, whose path carries the developer shared secret
   (qa-backend round 2 on #1293, 2026-12-08).

2. A LogRecord factory that redacts known secret-bearing URL shapes in the
   rendered message of EVERY record, whichever logger made it, so a future
   INFO line or a third-party library cannot reintroduce the leak. A record
   factory rather than a handler filter because it runs before any handler,
   pytest's capture included, sees the record.

Add a shape to `_PATTERNS` whenever a new outbound URL carries a key,
token or secret in its path or query.
"""
from __future__ import annotations

import logging
import re

QUIET_LOGGERS = ("httpx", "httpcore")

REDACTED = "[REDACTED]"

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


def redact(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


_installed = False


def install() -> None:
    """Idempotent. Quiets the HTTP client loggers and wraps the record factory."""
    global _installed
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    if _installed:
        return
    base_factory = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = base_factory(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:
            return record
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        return record

    logging.setLogRecordFactory(factory)
    _installed = True
