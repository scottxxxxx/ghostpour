"""Credentials in outbound URLs never reach a log record (qa-backend round 2
on #1293, 2026-12-08: httpx logs every request URL at INFO, the root logger
is INFO, and Amazon RVS carries the shared secret in the URL path)."""
import logging

import httpx
import pytest

import app.main  # noqa: F401  (installs log hygiene, as at startup)
from app import log_hygiene

SECRET = "FAKE-RVS-SHARED-SECRET-0123456789"
RVS = (f"https://appstore-sdk.amazon.com/version/1.0/verifyReceiptId/developer/{SECRET}"
       "/user/amzn1.account.USERID/receiptId/q1YqVrJSSs7P1UvMTazKz0tFFQ")
PLAY = ("https://androidpublisher.googleapis.com/androidpublisher/v3/applications/com.x/"
        "purchases/subscriptionsv2/tokens/PURCHASETOKEN.AO-J1Ox")


def test_http_client_loggers_are_quiet():
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


@pytest.mark.parametrize("url,secret_parts", [
    (RVS, [SECRET, "amzn1.account.USERID", "q1YqVrJSSs7P1UvMTazKz0tFFQ"]),
    (PLAY, ["PURCHASETOKEN.AO-J1Ox"]),
    (PLAY + ":acknowledge", ["PURCHASETOKEN.AO-J1Ox"]),
    ("https://example.com/x?a=1&key=AIzaSECRET&b=2", ["AIzaSECRET"]),
    ("https://example.com/x?access_token=ya29.SECRET", ["ya29.SECRET"]),
])
def test_known_shapes_are_redacted_in_any_logger(caplog, url, secret_parts):
    with caplog.at_level(logging.INFO):
        logging.getLogger("anything.at.all").info("calling %s now", url)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert log_hygiene.REDACTED in text
    for part in secret_parts:
        assert part not in text, text


def test_an_ordinary_url_is_left_alone(caplog):
    url = "https://api.storekit.itunes.apple.com/inApps/v1/subscriptions/2000000123456789"
    with caplog.at_level(logging.INFO):
        logging.getLogger("x").info("GET %s", url)
    assert url in caplog.records[-1].getMessage()


def test_an_httpx_request_url_never_reaches_a_record(caplog):
    """The real path: an httpx call to the RVS shape, with INFO capture on."""
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={}))
    with caplog.at_level(logging.INFO):
        with httpx.Client(transport=transport) as c:
            c.get(RVS)
    assert not [r for r in caplog.records if SECRET in r.getMessage()]


def test_uvicorn_access_lines_keep_their_shape_and_lose_the_token():
    """uvicorn's AccessFormatter unpacks record.args as a 5-tuple. A redaction
    that flattened args to None made that line a logging error and lost it;
    the /unsubscribe?token= link must log, redacted."""
    import io
    import logging.config
    from uvicorn.config import LOGGING_CONFIG
    logging.config.dictConfig(LOGGING_CONFIG)
    log_hygiene.install()
    access = logging.getLogger("uvicorn.access")
    buf = io.StringIO()
    access.handlers[0].stream = buf
    access.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET",
                "/unsubscribe?token=SECRET-UNSUB-TOKEN", "1.1", 200)
    out = buf.getvalue()
    assert "/unsubscribe?token=[REDACTED]" in out, out
    assert "SECRET-UNSUB-TOKEN" not in out
    assert "200" in out
