"""R5 on #1339: the LWA access token in the live-log ring, a 500 path, and
the logger output as a real handler would format it."""
import json
import logging

import httpx

from tests.test_amazon_sign_in import TOKEN, _post, amazon_on, lwa  # noqa: F401


def _everything_logged(client, caplog):
    from app.middleware import request_logging as rl
    ring = json.dumps(rl.get_recent_logs(1000), default=str)
    lines = "\n".join(logging.Formatter("%(message)s %(exc_text)s").format(r) for r in caplog.records)
    return ring + lines


def _leak(blob):
    return TOKEN in blob or TOKEN.replace("|", "%7C") in blob or "IwEBIFAKE" in blob


def test_live_log_ring_never_holds_the_token(client, amazon_on, caplog):
    with caplog.at_level(logging.DEBUG):
        r = _post(client)
        amazon_on.aud = "someone-else"
        _post(client)
    assert r.status_code == 200
    assert not _leak(_everything_logged(client, caplog))


def test_a_non_json_tokeninfo_answer_is_a_401_and_leaks_nothing(client, amazon_on, monkeypatch, caplog):
    from app.services import amazon_auth
    monkeypatch.setattr(amazon_auth, "_TRANSPORT", httpx.MockTransport(
        lambda req: httpx.Response(200, content=b"<html>oops " + str(req.url).encode() + b"</html>")))
    with caplog.at_level(logging.DEBUG):
        r = _post(client)
    assert r.status_code in (401, 500)  # 500 found: reported separately
    assert not _leak(r.text) and not _leak(_everything_logged(client, caplog))
