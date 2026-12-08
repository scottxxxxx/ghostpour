"""One rule for the caller's IP (QA round 5, 2026-12-08).

NPM, the only proxy in front of GP, overwrites X-Real-IP with the peer and
APPENDS the peer to X-Forwarded-For. Every per-IP limit read the FIRST XFF
entry, which the client writes, so rotating it walked past all of them.
Now: X-Real-IP, else the XFF entry `trusted_proxy_hops` from the right,
else the socket peer.
"""

import uuid

import pytest
from starlette.requests import Request

from app.services import client_ip as cip


def _req(headers: dict, peer: str | None = "10.9.9.9") -> Request:
    scope = {"type": "http", "method": "GET", "path": "/", "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
             "client": (peer, 1234) if peer else None}
    return Request(scope)


@pytest.fixture
def hops(monkeypatch):
    def set_(n):
        monkeypatch.setattr(cip, "_trusted_hops", lambda: n)
    set_(1)
    return set_


def test_a_spoofed_first_xff_entry_does_not_change_the_key(hops):
    a = cip.client_ip(_req({"X-Forwarded-For": "203.0.113.1, 198.51.100.7"}))
    b = cip.client_ip(_req({"X-Forwarded-For": "203.0.113.99, 198.51.100.7"}))
    assert a == b == "198.51.100.7"


def test_x_real_ip_wins(hops):
    r = _req({"X-Real-IP": "198.51.100.7", "X-Forwarded-For": "203.0.113.1, 192.0.2.5"})
    assert cip.client_ip(r) == "198.51.100.7"


def test_no_headers_falls_back_to_the_socket_peer(hops):
    assert cip.client_ip(_req({})) == "10.9.9.9"
    assert cip.client_ip(_req({}, peer=None)) == ""


def test_two_hops_reads_the_second_entry_from_the_right(hops):
    hops(2)
    r = _req({"X-Forwarded-For": "203.0.113.1, 198.51.100.7, 10.0.0.2"})
    assert cip.client_ip(r) == "198.51.100.7"
    # Fewer entries than hops: the chain is not ours, so trust the peer.
    assert cip.client_ip(_req({"X-Forwarded-For": "203.0.113.1"})) == "10.9.9.9"


def test_zero_hops_trusts_no_forwarding_header(hops):
    hops(0)
    r = _req({"X-Real-IP": "203.0.113.1", "X-Forwarded-For": "203.0.113.2"})
    assert cip.client_ip(r) == "10.9.9.9"


def test_the_setting_defaults_to_one_hop():
    from app.config import Settings
    assert Settings.model_fields["trusted_proxy_hops"].default == 1


def test_nothing_reads_a_forwarding_header_but_the_helper():
    """Every per-IP decision goes through client_ip. The request logger's
    X-Real-IP read is a log field, not a decision, and is allowed."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "app"
    pat = re.compile(r"""get\(\s*["'](x-forwarded-for|x-real-ip)["']""", re.I)
    hits = sorted(str(p.relative_to(root)) for p in root.rglob("*.py")
                  if pat.search(p.read_text()))
    assert hits == ["middleware/request_logging.py", "services/client_ip.py"], hits


def test_the_anonymous_mint_limit_holds_against_a_rotated_first_entry(client):
    """The worst one: N-400 is live with anonymous accounts, and one script
    rotating the first XFF entry could mint without limit."""
    codes = []
    for i in range(8):
        codes.append(client.post(
            "/auth/anonymous", json={"install_id": str(uuid.uuid4())},
            headers={"X-App-ID": "shouldersurf",
                     "X-Forwarded-For": f"203.0.113.{i}, 198.51.100.7"}).status_code)
    assert codes[:5] == [200] * 5 and set(codes[5:]) == {429}, codes
