"""qa-backend round 3 on #1301: what the record factory does NOT reach, and that it keeps
structured logging intact."""
import logging

import app.main  # noqa: F401  (installs log_hygiene)
from app.main import _ExtraRenderingFormatter

SECRET_URL = ("https://appstore-sdk.amazon.com/version/1.0/verifyReceiptId/"
              "developer/S3CR3T/user/amzn1.u/receiptId/R1")


def _fmt(record):
    return _ExtraRenderingFormatter("%(levelname)s %(name)s: %(message)s").format(record)


def test_args_survive_when_nothing_is_redacted(caplog):
    with caplog.at_level(logging.INFO):
        logging.getLogger("ghostpour.x").info("usage user=%s cost=%.2f", "u1", 0.5)
    r = caplog.records[-1]
    assert r.msg == "usage user=%s cost=%.2f" and r.args == ("u1", 0.5)


def test_extras_are_kept(caplog):
    with caplog.at_level(logging.INFO):
        logging.getLogger("ghostpour.x").info("cq_token_refreshed", extra={"cq_app": "a1", "expires_in": 3600})
    out = _fmt(caplog.records[-1])
    assert "cq_app=a1" in out and "expires_in=3600" in out


def test_secret_in_message_is_redacted(caplog):
    with caplog.at_level(logging.INFO):
        logging.getLogger("ghostpour.x").info("GET %s", SECRET_URL)
    assert "S3CR3T" not in _fmt(caplog.records[-1])


def test_secret_in_extra_is_redacted(caplog):
    with caplog.at_level(logging.INFO):
        logging.getLogger("ghostpour.x").warning("store_error", extra={"error": "Client error for url " + SECRET_URL})
    assert "S3CR3T" not in _fmt(caplog.records[-1])


def test_secret_in_exception_text_is_redacted(caplog):
    with caplog.at_level(logging.INFO):
        try:
            raise RuntimeError("Server error '500' for url '" + SECRET_URL + "'")
        except RuntimeError:
            logging.getLogger("ghostpour.x").exception("rvs failed")
    assert "S3CR3T" not in _fmt(caplog.records[-1])
