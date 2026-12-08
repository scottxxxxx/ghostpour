"""QA (qa-backend, round 5): /v1/support/message is unauthenticated and its per-IP limit (5 an
hour) keys on the FIRST X-Forwarded-For entry, which the caller writes. One
client rotating that entry sends unlimited mail to support@ through Resend."""
from unittest.mock import AsyncMock, patch


def test_rotating_first_xff_sends_unlimited_support_mail(client):
    sent = AsyncMock(return_value=type("R", (), {"sent": True})())
    with patch("app.routers.support.send_email", sent):
        codes = [client.post("/v1/support/message", json={"message": f"spam {i}"},
                             headers={"X-Forwarded-For": f"203.0.113.{i}, 10.0.0.1"}).status_code
                 for i in range(25)]
    print("codes", {c: codes.count(c) for c in set(codes)}, "emails", sent.await_count)
    assert sent.await_count <= 5, f"{sent.await_count} support emails from one client"
