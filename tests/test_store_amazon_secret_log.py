"""qa-backend round 2 on #1293. R2: Amazon's RVS shared secret is in the URL path. httpx logs every
request URL at INFO ('HTTP Request: GET <url>'), and GP's root logger is at
INFO, so the secret must not reach ANY log record, not just GP's own."""
import logging

from tests.test_store_amazon import (  # noqa: F401  (fixtures)
    RECEIPT, SECRET, _receipt, _verify, amazon, configured,
)


def test_the_shared_secret_never_reaches_any_log_record(configured, client, free_user, caplog):
    configured.receipts[RECEIPT] = (200, _receipt())
    with caplog.at_level(logging.INFO):
        r = _verify(client, free_user)
    assert r.status_code == 200, r.text
    leaked = [f"{rec.name}: {rec.getMessage()}" for rec in caplog.records
              if SECRET in rec.getMessage()]
    assert not leaked, leaked
